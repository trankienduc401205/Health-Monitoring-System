import hashlib
import tempfile
import unittest
from pathlib import Path

from werkzeug.security import generate_password_hash

from server import create_app, open_database, utc_now


class BackendCompatibilityTest(unittest.TestCase):
    DEVICE_ID = "esp32-compat-test"
    DEVICE_KEY = "test-only-device-key"
    PATIENT_ONE_PASSWORD = "test-only-password-one"
    PATIENT_TWO_PASSWORD = "test-only-password-two"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "backend-test.db"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-only-flask-secret",
            "DATABASE": self.database,
            "WTF_CSRF_ENABLED": False,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
        })
        self.client = self.app.test_client()

        now = utc_now().isoformat()
        with self.app.app_context(), open_database() as connection:
            patient_one = connection.execute(
                """
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('TEST-P001', 'Patient One', ?)
                """,
                (now,),
            )
            self.patient_one_id = patient_one.lastrowid
            patient_two = connection.execute(
                """
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('TEST-P002', 'Patient Two', ?)
                """,
                (now,),
            )
            self.patient_two_id = patient_two.lastrowid

            user_one = connection.execute(
                """
                INSERT INTO users (
                    username, password_hash, role, is_active, created_at, patient_id
                ) VALUES (?, ?, 'patient', 1, ?, ?)
                """,
                (
                    "patient-one",
                    generate_password_hash(self.PATIENT_ONE_PASSWORD, method="scrypt"),
                    now,
                    self.patient_one_id,
                ),
            )
            self.patient_one_user_id = user_one.lastrowid
            user_two = connection.execute(
                """
                INSERT INTO users (
                    username, password_hash, role, is_active, created_at, patient_id
                ) VALUES (?, ?, 'patient', 1, ?, ?)
                """,
                (
                    "patient-two",
                    generate_password_hash(self.PATIENT_TWO_PASSWORD, method="scrypt"),
                    now,
                    self.patient_two_id,
                ),
            )
            self.patient_two_user_id = user_two.lastrowid
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (self.patient_one_user_id, self.patient_one_id),
            )
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (self.patient_two_user_id, self.patient_two_id),
            )

            connection.execute(
                """
                INSERT INTO devices (device_id, api_key_hash, is_active, created_at)
                VALUES (?, ?, 1, ?)
                """,
                (
                    self.DEVICE_ID,
                    hashlib.sha256(self.DEVICE_KEY.encode("utf-8")).hexdigest(),
                    now,
                ),
            )
            active_session = connection.execute(
                """
                INSERT INTO measurement_sessions (
                    patient_id, device_id, started_at, status
                ) VALUES (?, ?, ?, 'active')
                """,
                (self.patient_one_id, self.DEVICE_ID, now),
            )
            self.active_session_id = active_session.lastrowid

            completed_session = connection.execute(
                """
                INSERT INTO measurement_sessions (
                    patient_id, device_id, started_at, ended_at, status
                ) VALUES (?, 'legacy-device', ?, ?, 'completed')
                """,
                (self.patient_two_id, now, now),
            )
            self.patient_two_session_id = completed_session.lastrowid
            connection.execute(
                """
                INSERT INTO measurements (
                    device_id, bpm, spo2, demo, received_at, patient_id, session_id
                ) VALUES ('legacy-device', 81, 96, 0, ?, ?, ?)
                """,
                (now, self.patient_two_id, self.patient_two_session_id),
            )

    def tearDown(self):
        self.temporary_directory.cleanup()

    @property
    def device_headers(self):
        return {"Authorization": f"Bearer {self.DEVICE_KEY}"}

    def current_esp32_payload(self, bpm=72.5, spo2=98.0, demo=False):
        return {
            "device_id": self.DEVICE_ID,
            "bpm": bpm,
            "spo2": spo2,
            "demo": demo,
            "session_id": self.active_session_id,
        }

    def login_patient_one(self):
        return self.client.post(
            "/api/auth/login",
            json={
                "username": "patient-one",
                "password": self.PATIENT_ONE_PASSWORD,
            },
        )

    def test_health_endpoint(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {"status": "running", "service": "ESP32 HTTP test"},
        )

    def test_device_session_requires_bearer_authentication(self):
        path = f"/api/device/measurement-session?device_id={self.DEVICE_ID}"
        missing = self.client.get(path)
        self.assertEqual(missing.status_code, 401)
        self.assertEqual(missing.get_json()["error"], "device_authentication_required")

        invalid = self.client.get(
            path,
            headers={"Authorization": "Bearer invalid-test-key"},
        )
        self.assertEqual(invalid.status_code, 403)
        self.assertEqual(invalid.get_json()["error"], "device_authentication_failed")

    def test_device_session_returns_current_esp32_contract(self):
        response = self.client.get(
            f"/api/device/measurement-session?device_id={self.DEVICE_ID}",
            headers=self.device_headers,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json(),
            {
                "session_id": self.active_session_id,
                "device_id": self.DEVICE_ID,
                "started_at": response.get_json()["started_at"],
                "status": "active",
            },
        )

    def test_measurement_post_requires_valid_device_bearer(self):
        payload = self.current_esp32_payload()
        missing = self.client.post("/api/measurements", json=payload)
        self.assertEqual(missing.status_code, 401)

        invalid = self.client.post(
            "/api/measurements",
            headers={"Authorization": "Bearer invalid-test-key"},
            json=payload,
        )
        self.assertEqual(invalid.status_code, 403)

    def test_current_esp32_json_is_accepted_without_contract_changes(self):
        response = self.client.post(
            "/api/measurements",
            headers=self.device_headers,
            json=self.current_esp32_payload(),
        )
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["status"], "received")
        self.assertEqual(body["message"], "HTTP POST test succeeded")
        self.assertEqual(
            body["classification"],
            {"status": "not_implemented", "label": None},
        )
        self.assertIn("received_at", body)

    def test_bpm_and_spo2_are_saved_and_read_back(self):
        response = self.client.post(
            "/api/measurements",
            headers=self.device_headers,
            json=self.current_esp32_payload(bpm=76.4, spo2=97.2),
        )
        self.assertEqual(response.status_code, 200)

        with self.app.app_context(), open_database() as connection:
            row = connection.execute(
                """
                SELECT device_id, bpm, spo2, demo, patient_id, session_id
                FROM measurements
                WHERE patient_id = ?
                ORDER BY id DESC LIMIT 1
                """,
                (self.patient_one_id,),
            ).fetchone()

        self.assertEqual(row["device_id"], self.DEVICE_ID)
        self.assertAlmostEqual(row["bpm"], 76.4)
        self.assertAlmostEqual(row["spo2"], 97.2)
        self.assertEqual(row["demo"], 0)
        self.assertEqual(row["patient_id"], self.patient_one_id)
        self.assertEqual(row["session_id"], self.active_session_id)

    def test_login_and_logout_preserve_current_session_contract(self):
        login = self.login_patient_one()
        self.assertEqual(login.status_code, 200)
        self.assertEqual(login.get_json()["status"], "logged_in")
        self.assertNotIn("role", login.get_json()["user"])

        authenticated = self.client.get("/api/auth/session")
        self.assertTrue(authenticated.get_json()["authenticated"])

        logout = self.client.post("/api/auth/logout", json={})
        self.assertEqual(logout.status_code, 200)
        self.assertEqual(logout.get_json(), {"status": "logged_out"})
        self.assertFalse(self.client.get("/api/auth/session").get_json()["authenticated"])

    def test_patient_cannot_read_another_patients_measurements(self):
        self.assertEqual(self.login_patient_one().status_code, 200)

        own_history = self.client.get("/api/measurements?limit=100")
        self.assertEqual(own_history.status_code, 200)
        self.assertEqual(own_history.get_json(), [])

        other_patient_admin_route = self.client.get(
            f"/api/admin/patients/{self.patient_two_id}/measurements"
        )
        self.assertEqual(other_patient_admin_route.status_code, 404)
        self.assertEqual(other_patient_admin_route.get_json()["error"], "not_found")


if __name__ == "__main__":
    unittest.main()
