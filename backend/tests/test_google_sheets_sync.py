import hashlib
import tempfile
import threading
import unittest
from pathlib import Path

from google_sheets_sync import (
    GoogleSheetsSynchronizer,
    SHEET_HEADERS,
    start_google_sheets_worker,
)
from server import create_app, open_database, utc_now


class FakeRequest:
    def __init__(self, result=None, callback=None):
        self.result = result or {}
        self.callback = callback

    def execute(self):
        if self.callback:
            self.callback()
        return self.result


class FakeValues:
    def __init__(self, rows=None):
        self.rows = rows or []
        self.appended = []
        self.updated = []

    def get(self, **kwargs):
        if kwargs["range"].endswith("A1:J1"):
            result = {"values": [SHEET_HEADERS]}
        else:
            result = {"values": self.rows}
        return FakeRequest(result)

    def update(self, **kwargs):
        return FakeRequest(callback=lambda: self.updated.append(kwargs["body"]["values"][0]))

    def append(self, **kwargs):
        return FakeRequest(callback=lambda: self.appended.append(kwargs["body"]["values"][0]))


class FakeSpreadsheets:
    def __init__(self, values):
        self._values = values

    def values(self):
        return self._values


class FakeService:
    def __init__(self, rows=None):
        self.values_api = FakeValues(rows)
        self._spreadsheets = FakeSpreadsheets(self.values_api)

    def spreadsheets(self):
        return self._spreadsheets


class GoogleSheetsSyncTest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "test.db"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-only-secret",
            "DATABASE": self.database,
            "WTF_CSRF_ENABLED": False,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
        })
        self.client = self.app.test_client()
        now = utc_now().isoformat()
        with self.app.app_context(), open_database() as connection:
            patient = connection.execute(
                """
                INSERT INTO patients (patient_code, full_name, date_of_birth, phone, created_at)
                VALUES ('BN001', 'Must Stay Private', '2000-01-01', '0900000000', ?)
                """,
                (now,),
            )
            self.patient_id = patient.lastrowid
            connection.execute(
                "INSERT INTO devices (device_id, api_key_hash, created_at) VALUES (?, ?, ?)",
                ("esp32-test", hashlib.sha256(b"device-secret").hexdigest(), now),
            )
            measurement_session = connection.execute(
                """
                INSERT INTO measurement_sessions (patient_id, device_id, started_at, status)
                VALUES (?, 'esp32-test', ?, 'active')
                """,
                (self.patient_id, now),
            )
            self.session_id = measurement_session.lastrowid

    def tearDown(self):
        self.temporary_directory.cleanup()

    def post_measurement(self, demo=False):
        return self.client.post(
            "/api/measurements",
            headers={"Authorization": "Bearer device-secret"},
            json={
                "device_id": "esp32-test",
                "bpm": 72,
                "spo2": 98,
                "demo": demo,
                "session_id": self.session_id,
            },
        )

    def test_real_measurement_is_enqueued_but_demo_is_not(self):
        self.assertEqual(self.post_measurement(demo=False).status_code, 200)
        self.assertEqual(self.post_measurement(demo=True).status_code, 200)
        with self.app.app_context(), open_database() as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM measurements").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT count(*) FROM google_sheets_outbox").fetchone()[0], 1)

    def test_sync_uses_only_allowed_columns(self):
        self.assertEqual(self.post_measurement().status_code, 200)
        fake_service = FakeService()
        synchronizer = GoogleSheetsSynchronizer(
            self.database,
            "sheet-id",
            service_factory=lambda: fake_service,
        )
        self.assertEqual(synchronizer.sync_once(), 1)
        row = fake_service.values_api.appended[0]
        self.assertEqual(len(row), 10)
        self.assertEqual(row[2], "BN001")
        self.assertNotIn("Must Stay Private", row)
        self.assertNotIn("2000-01-01", row)
        self.assertNotIn("0900000000", row)

    def test_existing_measurement_id_is_not_appended_twice(self):
        self.assertEqual(self.post_measurement().status_code, 200)
        with self.app.app_context(), open_database() as connection:
            measurement_id = connection.execute("SELECT id FROM measurements").fetchone()[0]
        fake_service = FakeService(rows=[[SHEET_HEADERS[0]], [str(measurement_id)]])
        synchronizer = GoogleSheetsSynchronizer(
            self.database,
            "sheet-id",
            service_factory=lambda: fake_service,
        )
        self.assertEqual(synchronizer.sync_once(), 1)
        self.assertEqual(fake_service.values_api.appended, [])
        with self.app.app_context(), open_database() as connection:
            status = connection.execute(
                "SELECT status FROM google_sheets_outbox WHERE measurement_id = ?",
                (measurement_id,),
            ).fetchone()[0]
        self.assertEqual(status, "synced")

    def test_google_failure_keeps_outbox_pending_for_retry(self):
        self.assertEqual(self.post_measurement().status_code, 200)

        def unavailable_service():
            raise RuntimeError("Google Sheets unavailable")

        synchronizer = GoogleSheetsSynchronizer(
            self.database,
            "sheet-id",
            service_factory=unavailable_service,
        )
        self.assertEqual(synchronizer.sync_once(), 0)
        with self.app.app_context(), open_database() as connection:
            outbox = connection.execute(
                """
                SELECT status, attempt_count, last_error
                FROM google_sheets_outbox
                """
            ).fetchone()
        self.assertEqual(outbox["status"], "pending")
        self.assertEqual(outbox["attempt_count"], 1)
        self.assertIn("unavailable", outbox["last_error"])

    def test_only_one_worker_holds_the_sqlite_lease(self):
        first = GoogleSheetsSynchronizer(self.database, "sheet-id")
        second = GoogleSheetsSynchronizer(self.database, "sheet-id")
        self.assertTrue(first.acquire_or_renew_lease())
        self.assertFalse(second.acquire_or_renew_lease())

    def test_worker_stops_promptly_without_pending_rows(self):
        stop_event = threading.Event()
        _synchronizer, thread = start_google_sheets_worker(
            self.database,
            "sheet-id",
            stop_event=stop_event,
            poll_seconds=60,
        )
        stop_event.set()
        thread.join(timeout=2)
        self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
