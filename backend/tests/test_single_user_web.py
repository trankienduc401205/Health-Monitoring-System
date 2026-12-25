import tempfile
import unittest
from pathlib import Path

from werkzeug.security import generate_password_hash

from server import create_app, open_database, utc_now


class SingleUserWebTest(unittest.TestCase):
    PASSWORD = "test-only-user-password"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "single-user-web.db"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-only-single-user-secret",
            "DATABASE": self.database,
            "WTF_CSRF_ENABLED": False,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
        })
        self.client = self.app.test_client()
        now = utc_now().isoformat()

        with self.app.app_context(), open_database() as connection:
            own_profile = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('USER-P001', 'Current User', ?)
            """, (now,))
            self.own_patient_id = own_profile.lastrowid
            other_profile = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('USER-P002', 'Other User', ?)
            """, (now,))
            self.other_patient_id = other_profile.lastrowid

            own_user = connection.execute("""
                INSERT INTO users
                    (username, password_hash, role, is_active, created_at, patient_id)
                VALUES (?, ?, 'patient', 1, ?, ?)
            """, (
                "current-user",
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
                "other-user",
                generate_password_hash("test-only-other-password", method="scrypt"),
                now,
                self.other_patient_id,
            ))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (other_user.lastrowid, self.other_patient_id),
            )

            connection.execute("""
                INSERT INTO measurements
                    (device_id, bpm, spo2, demo, received_at, patient_id)
                VALUES ('own-device', 70, 98, 1, ?, ?)
            """, (now, self.own_patient_id))
            connection.execute("""
                INSERT INTO measurements
                    (device_id, bpm, spo2, demo, received_at, patient_id)
                VALUES ('other-device', 90, 95, 1, ?, ?)
            """, (now, self.other_patient_id))

    def tearDown(self):
        self.temporary_directory.cleanup()

    def login(self):
        return self.client.post("/api/auth/login", json={
            "username": "current-user",
            "password": self.PASSWORD,
        })

    def test_login_and_legacy_pages_use_the_common_dashboard(self):
        response = self.login()
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("role", response.get_json()["user"])

        dashboard = self.client.get("/dashboard")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b'data-page="user"', dashboard.data)
        self.assertEqual(self.client.get("/admin").location, "/dashboard")
        self.assertEqual(self.client.get("/patient").location, "/dashboard")

    def test_user_profile_and_history_are_scoped_to_current_account(self):
        self.assertEqual(self.login().status_code, 200)
        profile = self.client.get("/api/user/profile")
        self.assertEqual(profile.status_code, 200)
        self.assertEqual(profile.get_json()["id"], self.own_patient_id)

        history = self.client.get("/api/measurements?limit=100")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(len(history.get_json()), 1)
        self.assertEqual(history.get_json()[0]["device_id"], "own-device")

    def test_legacy_patient_apis_and_all_admin_apis_are_disabled(self):
        self.assertEqual(self.login().status_code, 200)
        self.assertEqual(self.client.get("/api/patient/profile").status_code, 404)
        self.assertEqual(self.client.get("/api/patient/monitoring").status_code, 404)

        admin_paths = (
            "/api/admin/patients",
            f"/api/admin/patients/{self.other_patient_id}/measurements",
            f"/api/admin/patients/{self.other_patient_id}/monitoring",
            "/api/admin/measurement-sessions/active",
        )
        for path in admin_paths:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 404, path)
            self.assertEqual(response.get_json()["error"], "not_found", path)

        admin_posts = (
            ("/api/admin/patients", {"patient_code": "BLOCKED", "full_name": "Blocked"}),
            ("/api/admin/users", {
                "username": "blocked-user",
                "password": "test-only-blocked-password",
                "patient_id": self.other_patient_id,
            }),
            ("/api/admin/measurement-sessions/start", {
                "patient_id": self.other_patient_id,
                "device_id": "blocked-device",
            }),
            ("/api/admin/measurement-sessions/1/end", {}),
        )
        for path, payload in admin_posts:
            response = self.client.post(path, json=payload)
            self.assertEqual(response.status_code, 404, path)
            self.assertEqual(response.get_json()["error"], "not_found", path)

        with self.app.app_context(), open_database() as connection:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM patients WHERE patient_code = 'BLOCKED'"
                ).fetchone()[0],
                0,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM users WHERE username = 'blocked-user'"
                ).fetchone()[0],
                0,
            )

    def test_user_without_internal_profile_cannot_read_global_history(self):
        now = utc_now().isoformat()
        with self.app.app_context(), open_database() as connection:
            connection.execute("""
                INSERT INTO users
                    (username, password_hash, role, is_active, created_at, patient_id)
                VALUES (?, ?, 'admin', 1, ?, NULL)
            """, (
                "legacy-no-profile",
                generate_password_hash("test-only-legacy-password", method="scrypt"),
                now,
            ))

        login = self.client.post("/api/auth/login", json={
            "username": "legacy-no-profile",
            "password": "test-only-legacy-password",
        })
        self.assertEqual(login.status_code, 200)
        self.assertEqual(self.client.get("/dashboard").status_code, 200)
        response = self.client.get("/api/measurements?limit=100")
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["error"], "health_profile_unavailable")


if __name__ == "__main__":
    unittest.main()
