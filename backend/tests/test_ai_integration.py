import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from werkzeug.security import generate_password_hash

from server import create_app, open_database, utc_now


class AiIntegrationTest(unittest.TestCase):
    PASSWORD = "test-only-ai-integration-password"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "ai-integration.db"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-only-ai-integration-secret",
            "DATABASE": self.database,
            "WTF_CSRF_ENABLED": False,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
        })
        self.client = self.app.test_client()
        now = utc_now().isoformat()

        with self.app.app_context(), open_database() as connection:
            own_patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('AI-P001', 'AI Test User', ?)
            """, (now,))
            self.own_patient_id = own_patient.lastrowid
            other_patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('AI-P002', 'Other AI User', ?)
            """, (now,))
            self.other_patient_id = other_patient.lastrowid

            own_user = connection.execute("""
                INSERT INTO users
                    (username, password_hash, role, is_active, created_at, patient_id)
                VALUES (?, ?, 'patient', 1, ?, ?)
            """, (
                "ai-user",
                generate_password_hash(self.PASSWORD, method="scrypt"),
                now,
                self.own_patient_id,
            ))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (own_user.lastrowid, self.own_patient_id),
            )

            other_user = connection.execute("""
                INSERT INTO users
                    (username, password_hash, role, is_active, created_at, patient_id)
                VALUES (?, ?, 'patient', 1, ?, ?)
            """, (
                "other-ai-user",
                generate_password_hash("test-only-other-ai-password", method="scrypt"),
                now,
                self.other_patient_id,
            ))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (other_user.lastrowid, self.other_patient_id),
            )

    def tearDown(self):
        self.temporary_directory.cleanup()

    def login(self):
        return self.client.post("/api/auth/login", json={
            "username": "ai-user",
            "password": self.PASSWORD,
        })

    def insert_session(self, patient_id, bpm_values, spo2_values, *, naive=False):
        count = max(len(bpm_values), len(spo2_values))
        end_time = utc_now() - timedelta(seconds=5)
        start_time = end_time - timedelta(seconds=20 * max(0, count - 1))
        with self.app.app_context(), open_database() as connection:
            session = connection.execute("""
                INSERT INTO measurement_sessions
                    (patient_id, device_id, started_at, status)
                VALUES (?, ?, ?, 'completed')
            """, (patient_id, f"ai-device-{patient_id}", start_time.isoformat()))
            session_id = session.lastrowid
            for index in range(count):
                timestamp = start_time + timedelta(seconds=20 * index)
                timestamp_text = (
                    timestamp.replace(tzinfo=None).isoformat()
                    if naive else timestamp.isoformat()
                )
                connection.execute("""
                    INSERT INTO measurements (
                        device_id, bpm, spo2, demo, received_at,
                        patient_id, session_id
                    ) VALUES (?, ?, ?, 1, ?, ?, ?)
                """, (
                    f"ai-device-{patient_id}",
                    bpm_values[index] if index < len(bpm_values) else 72.0,
                    spo2_values[index] if index < len(spo2_values) else 97.0,
                    timestamp_text,
                    patient_id,
                    session_id,
                ))
        return session_id

    def test_ai_endpoint_requires_authentication(self):
        response = self.client.get("/api/user/ai-trends")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.get_json()["error"], "authentication_required")

    def test_missing_measurements_return_insufficient_data(self):
        self.assertEqual(self.login().status_code, 200)
        response = self.client.get("/api/user/ai-trends")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["bpm"]["label"], "INSUFFICIENT_DATA")
        self.assertEqual(body["spo2"]["label"], "INSUFFICIENT_DATA")
        self.assertEqual(body["bpm"]["sample_count"], 0)
        analyzed_at = datetime.fromisoformat(body["analyzed_at"])
        self.assertIsNotNone(analyzed_at.utcoffset())

    def test_valid_response_keeps_bpm_and_spo2_independent(self):
        self.insert_session(
            self.own_patient_id,
            [70, 71, 72, 73, 74, 75],
            [98.0, 97.7, 97.4, 97.1, 96.8, 96.5],
        )
        self.assertEqual(self.login().status_code, 200)
        response = self.client.get("/api/user/ai-trends")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["status"], "analyzed")
        self.assertEqual(body["bpm"]["label"], "INCREASING")
        self.assertEqual(body["spo2"]["label"], "DECREASING")
        self.assertEqual(body["bpm"]["sample_count"], 6)
        self.assertEqual(body["spo2"]["sample_count"], 6)

    def test_patient_ownership_isolation(self):
        own_session = self.insert_session(
            self.own_patient_id,
            [70, 71, 72, 73, 74, 75],
            [97.0] * 6,
        )
        self.insert_session(
            self.other_patient_id,
            [90, 88, 86, 84, 82, 80],
            [95.0, 96.0, 94.0, 96.0, 94.0, 96.0],
        )
        self.assertEqual(self.login().status_code, 200)
        body = self.client.get("/api/user/ai-trends").get_json()
        self.assertEqual(body["session_id"], own_session)
        self.assertEqual(body["bpm"]["label"], "INCREASING")

    def test_latest_session_is_not_combined_with_older_session(self):
        self.insert_session(
            self.own_patient_id,
            [70, 71, 72, 73, 74, 75],
            [97.0] * 6,
        )
        latest_session = self.insert_session(
            self.own_patient_id,
            [80, 81],
            [96.0, 96.2],
        )
        self.assertEqual(self.login().status_code, 200)
        body = self.client.get("/api/user/ai-trends").get_json()
        self.assertEqual(body["session_id"], latest_session)
        self.assertEqual(body["bpm"]["label"], "INSUFFICIENT_DATA")
        self.assertEqual(body["bpm"]["sample_count"], 2)
        self.assertEqual(body["spo2"]["sample_count"], 2)

    def test_timezone_naive_measurements_are_not_guessed(self):
        session_id = self.insert_session(
            self.own_patient_id,
            [70, 71, 72, 73, 74, 75],
            [96.0, 96.3, 96.6, 96.9, 97.2, 97.5],
            naive=True,
        )
        self.assertEqual(self.login().status_code, 200)
        body = self.client.get("/api/user/ai-trends").get_json()
        self.assertEqual(body["session_id"], session_id)
        self.assertEqual(body["bpm"]["label"], "INSUFFICIENT_DATA")
        self.assertEqual(body["bpm"]["sample_count"], 0)

    def test_dashboard_contains_ai_elements_and_disclaimer(self):
        self.assertEqual(self.login().status_code, 200)
        response = self.client.get("/dashboard")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Phân tích xu hướng AI".encode(), response.data)
        self.assertIn(b'id="ai-bpm-card"', response.data)
        self.assertIn(b'id="ai-spo2-card"', response.data)
        self.assertIn("không dùng để chẩn đoán y khoa".encode(), response.data)

    def test_existing_measurement_history_contract_is_unchanged(self):
        self.insert_session(self.own_patient_id, [72], [98])
        self.assertEqual(self.login().status_code, 200)
        response = self.client.get("/api/measurements?limit=100")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(set(response.get_json()[0]), {
            "id", "device_id", "bpm", "spo2", "demo", "received_at",
        })


if __name__ == "__main__":
    unittest.main()
