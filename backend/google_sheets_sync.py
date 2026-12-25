"""Reliable, asynchronous Google Sheets synchronization for measurements."""

import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone


SHEETS_SCOPE = "https://www.googleapis.com/auth/spreadsheets"
SHEET_RANGE = "Measurements!A:J"
SHEET_ID_RANGE = "Measurements!A:A"
SHEET_HEADER_RANGE = "Measurements!A1:J1"
GOOGLE_REQUEST_TIMEOUT_SECONDS = 15
SHEET_HEADERS = [
    "measurement_id",
    "session_id",
    "patient_code",
    "recorded_at",
    "device_id",
    "bpm",
    "spo2",
    "reference_bpm",
    "quality_flag",
    "label",
]


def utc_now():
    return datetime.now(timezone.utc)


def isoformat(value):
    return value.isoformat()


def build_google_sheets_service(
    credentials_path=None,
    request_timeout=GOOGLE_REQUEST_TIMEOUT_SECONDS,
):
    """Build the client lazily so the Flask POST path never imports Google SDKs."""
    import httplib2
    from google_auth_httplib2 import AuthorizedHttp
    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build

    credential_file = (
        os.fspath(credentials_path)
        if credentials_path is not None
        else os.environ["GOOGLE_APPLICATION_CREDENTIALS"]
    )
    credentials = Credentials.from_service_account_file(
        credential_file,
        scopes=[SHEETS_SCOPE],
    )
    authorized_http = AuthorizedHttp(
        credentials,
        http=httplib2.Http(timeout=request_timeout),
    )
    return build("sheets", "v4", http=authorized_http, cache_discovery=False)


class GoogleSheetsSynchronizer:
    """Synchronize an SQLite outbox while holding a cross-process lease."""

    LEASE_NAME = "google_sheets_measurements"

    def __init__(
        self,
        database_path,
        sheet_id,
        service_factory=build_google_sheets_service,
        poll_seconds=5,
        lease_seconds=300,
        batch_size=50,
    ):
        self.database_path = str(database_path)
        self.sheet_id = sheet_id
        self.service_factory = service_factory
        self.poll_seconds = poll_seconds
        self.lease_seconds = lease_seconds
        self.batch_size = batch_size
        self.owner_id = f"{os.getpid()}-{uuid.uuid4().hex}"
        self._service = None

    @contextmanager
    def _open_database(self):
        connection = sqlite3.connect(self.database_path, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            yield connection
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def acquire_or_renew_lease(self):
        now = utc_now()
        expires_at = now + timedelta(seconds=self.lease_seconds)
        with self._open_database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT OR IGNORE INTO sync_leases (name, owner_id, expires_at)
                VALUES (?, '', '')
                """,
                (self.LEASE_NAME,),
            )
            cursor = connection.execute(
                """
                UPDATE sync_leases
                SET owner_id = ?, expires_at = ?
                WHERE name = ?
                  AND (owner_id = ? OR expires_at <= ?)
                """,
                (
                    self.owner_id,
                    isoformat(expires_at),
                    self.LEASE_NAME,
                    self.owner_id,
                    isoformat(now),
                ),
            )
            return cursor.rowcount == 1

    def release_lease(self):
        """Release only this worker's lease so a restart can resume immediately."""
        with self._open_database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute(
                """
                UPDATE sync_leases
                SET owner_id = '', expires_at = ''
                WHERE name = ? AND owner_id = ?
                """,
                (self.LEASE_NAME, self.owner_id),
            )
            return cursor.rowcount == 1

    def _pending_rows(self):
        with self._open_database() as connection:
            return connection.execute(
                """
                SELECT o.measurement_id, m.session_id, p.patient_code,
                       m.received_at AS recorded_at, m.device_id, m.bpm, m.spo2,
                       m.reference_bpm, m.quality_flag, m.label
                FROM google_sheets_outbox AS o
                JOIN measurements AS m ON m.id = o.measurement_id
                JOIN patients AS p ON p.id = m.patient_id
                WHERE o.status = 'pending' AND o.next_attempt_at <= ?
                  AND m.demo = 0
                ORDER BY o.measurement_id
                LIMIT ?
                """,
                (isoformat(utc_now()), self.batch_size),
            ).fetchall()

    def _service_client(self):
        if self._service is None:
            self._service = self.service_factory()
        return self._service

    def _existing_measurement_ids(self, service):
        result = service.spreadsheets().values().get(
            spreadsheetId=self.sheet_id,
            range=SHEET_ID_RANGE,
        ).execute()
        return {
            str(row[0]).strip()
            for row in result.get("values", [])
            if row and str(row[0]).strip() != SHEET_HEADERS[0]
        }

    def _ensure_header(self, service):
        values_api = service.spreadsheets().values()
        result = values_api.get(
            spreadsheetId=self.sheet_id,
            range=SHEET_HEADER_RANGE,
        ).execute()
        rows = result.get("values", [])
        if not rows:
            values_api.update(
                spreadsheetId=self.sheet_id,
                range=SHEET_HEADER_RANGE,
                valueInputOption="RAW",
                body={"values": [SHEET_HEADERS]},
            ).execute()
            return
        if rows[0] != SHEET_HEADERS:
            raise RuntimeError(
                "Measurements header does not match the required 10 columns"
            )

    def _mark_synced(self, measurement_id):
        now = isoformat(utc_now())
        with self._open_database() as connection:
            connection.execute(
                """
                UPDATE google_sheets_outbox
                SET status = 'synced', synced_at = ?, last_error = NULL
                WHERE measurement_id = ? AND status = 'pending'
                """,
                (now, measurement_id),
            )

    def _mark_failed(self, measurement_id, error):
        with self._open_database() as connection:
            row = connection.execute(
                "SELECT attempt_count FROM google_sheets_outbox WHERE measurement_id = ?",
                (measurement_id,),
            ).fetchone()
            attempt_count = (row["attempt_count"] if row else 0) + 1
            delay = min(3600, 5 * (2 ** min(attempt_count - 1, 10)))
            next_attempt = utc_now() + timedelta(seconds=delay)
            connection.execute(
                """
                UPDATE google_sheets_outbox
                SET attempt_count = ?, next_attempt_at = ?, last_error = ?
                WHERE measurement_id = ? AND status = 'pending'
                """,
                (
                    attempt_count,
                    isoformat(next_attempt),
                    str(error)[:1000],
                    measurement_id,
                ),
            )

    @staticmethod
    def _sheet_row(row):
        return [
            row["measurement_id"],
            row["session_id"],
            row["patient_code"],
            row["recorded_at"],
            row["device_id"],
            row["bpm"],
            row["spo2"],
            row["reference_bpm"] if row["reference_bpm"] is not None else "",
            row["quality_flag"] if row["quality_flag"] is not None else "",
            row["label"] if row["label"] is not None else "",
        ]

    def sync_once(self):
        if not self.acquire_or_renew_lease():
            return 0

        rows = self._pending_rows()
        if not rows:
            return 0

        try:
            service = self._service_client()
            self._ensure_header(service)
            existing_ids = self._existing_measurement_ids(service)
        except Exception as exc:
            self._service = None
            for row in rows:
                self._mark_failed(row["measurement_id"], exc)
            return 0

        synced = 0
        for row in rows:
            measurement_id = row["measurement_id"]
            try:
                if not self.acquire_or_renew_lease():
                    break
                if str(measurement_id) not in existing_ids:
                    service.spreadsheets().values().append(
                        spreadsheetId=self.sheet_id,
                        range=SHEET_RANGE,
                        valueInputOption="RAW",
                        insertDataOption="INSERT_ROWS",
                        body={"values": [self._sheet_row(row)]},
                    ).execute()
                    existing_ids.add(str(measurement_id))
                self._mark_synced(measurement_id)
                synced += 1
            except Exception as exc:
                self._service = None
                self._mark_failed(measurement_id, exc)
        return synced

    def run_forever(self, stop_event=None):
        stop_event = stop_event or threading.Event()
        while not stop_event.is_set():
            try:
                self.sync_once()
            except Exception:
                # Keep the daemon alive; failures remain in the durable outbox.
                print("Google Sheets sync error; pending rows retained.", flush=True)
                self._service = None
            stop_event.wait(self.poll_seconds)


def start_google_sheets_worker(database_path, sheet_id, stop_event=None, **kwargs):
    synchronizer = GoogleSheetsSynchronizer(database_path, sheet_id, **kwargs)
    thread = threading.Thread(
        target=synchronizer.run_forever,
        args=(stop_event,),
        name="google-sheets-outbox",
        daemon=True,
    )
    thread.start()
    return synchronizer, thread
