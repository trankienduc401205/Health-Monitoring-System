import re
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from werkzeug.security import generate_password_hash

import server
import local_health_monitor_runtime as local_runtime


class AdminReadOnlyAuthenticationTest(unittest.TestCase):
    PATIENT_PASSWORD = "Patient-Test-Password-2026"
    ADMIN_PASSWORD = "Admin-Test-Password-2026"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "isolated-admin-test.db"
        self.app = server.create_app({
            "TESTING": True,
            "SECRET_KEY": "synthetic-flask-secret-for-admin-tests",
            "DATABASE": str(self.database),
            "OTP_HMAC_SECRET": "synthetic-admin-otp-hmac-secret",
            "OTP_TTL_SECONDS": 300,
            "OTP_MAX_ATTEMPTS": 3,
            "WTF_CSRF_ENABLED": True,
            "RATELIMIT_ENABLED": False,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
            "AI_TRENDS_MODE": "synthetic",
        })
        self._seed_accounts_and_measurements()

    def tearDown(self):
        self.temporary_directory.cleanup()

    def _seed_accounts_and_measurements(self):
        now = server.utc_now()
        created_at = now.isoformat()
        with self.app.app_context(), server.open_database() as connection:
            patient_ids = []
            user_ids = []
            for index, username in enumerate(("patient-one", "patient-two"), start=1):
                patient = connection.execute(
                    """
                    INSERT INTO patients (patient_code, full_name, created_at)
                    VALUES (?, ?, ?)
                    """,
                    (f"TEST-{index:03d}", f"Synthetic Patient {index}", created_at),
                )
                user = connection.execute(
                    """
                    INSERT INTO users (
                        username, password_hash, role, is_active, created_at, patient_id
                    ) VALUES (?, ?, 'patient', 1, ?, ?)
                    """,
                    (
                        username,
                        generate_password_hash(self.PATIENT_PASSWORD, method="scrypt"),
                        created_at,
                        patient.lastrowid,
                    ),
                )
                connection.execute(
                    "UPDATE patients SET account_id = ? WHERE id = ?",
                    (user.lastrowid, patient.lastrowid),
                )
                patient_ids.append(patient.lastrowid)
                user_ids.append(user.lastrowid)

            admin = connection.execute(
                """
                INSERT INTO users (
                    username, password_hash, role, is_active, created_at, patient_id
                ) VALUES ('readonly-admin', ?, 'admin', 1, ?, NULL)
                """,
                (
                    generate_password_hash(self.ADMIN_PASSWORD, method="scrypt"),
                    created_at,
                ),
            )
            connection.execute(
                """
                INSERT INTO telegram_accounts (
                    user_id, telegram_user_id, telegram_chat_id,
                    telegram_username, verified_at
                ) VALUES (?, 700001, 800001, 'synthetic_admin', ?)
                """,
                (admin.lastrowid, created_at),
            )

            for index, patient_id in enumerate(patient_ids, start=1):
                session_row = connection.execute(
                    """
                    INSERT INTO measurement_sessions (
                        patient_id, device_id, started_at, status
                    ) VALUES (?, ?, ?, 'completed')
                    """,
                    (patient_id, f"synthetic-device-{index}", created_at),
                )
                connection.execute(
                    """
                    INSERT INTO measurements (
                        device_id, bpm, spo2, demo, received_at,
                        patient_id, session_id
                    ) VALUES (?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        f"synthetic-device-{index}",
                        70 + index,
                        98 - index,
                        (now + timedelta(seconds=index)).isoformat(),
                        patient_id,
                        session_row.lastrowid,
                    ),
                )

        self.patient_ids = patient_ids
        self.patient_user_ids = user_ids
        self.admin_user_id = admin.lastrowid

    @staticmethod
    def _csrf(client):
        response = client.get("/api/auth/csrf")
        if response.status_code != 200:
            raise AssertionError("Unable to create isolated CSRF token")
        return response.get_json()["csrf_token"]

    def _post(self, client, path, payload):
        return client.post(
            path,
            json=payload,
            headers={"X-CSRFToken": self._csrf(client)},
        )

    def _patient_login(self, client, username="patient-one"):
        return self._post(
            client,
            "/api/auth/login",
            {"username": username, "password": self.PATIENT_PASSWORD},
        )

    def _begin_admin_login(self, client):
        delivered = []

        def capture_message(_chat_id, text):
            match = re.search(r"\b(\d{6})\b", text)
            if match is None:
                raise AssertionError("Synthetic ADMIN OTP was not generated")
            delivered.append(match.group(1))

        with patch.object(server, "send_telegram_message", side_effect=capture_message):
            response = self._post(
                client,
                "/api/auth/login",
                {"username": "readonly-admin", "password": self.ADMIN_PASSWORD},
            )
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.get_json()["status"], "admin_otp_required")
        self.assertEqual(len(delivered), 1)
        return delivered[0]

    def _complete_admin_login(self, client):
        otp = self._begin_admin_login(client)
        response = self._post(client, "/api/auth/admin-otp/verify", {"otp": otp})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["user"]["role"], "admin")
        return otp

    def test_public_registration_creates_patient_without_telegram_or_admin_role(self):
        client = self.app.test_client()
        with patch.object(server, "send_telegram_message") as telegram_send:
            response = self._post(
                client,
                "/api/auth/register",
                {
                    "username": "public-user",
                    "password": "Public-Test-Password-2026",
                    "password_confirmation": "Public-Test-Password-2026",
                    "role": "admin",
                },
            )
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.get_json()["status"], "account_created")
        telegram_send.assert_not_called()
        with self.app.app_context(), server.open_database() as connection:
            user = connection.execute(
                "SELECT role, patient_id FROM users WHERE username = 'public-user'"
            ).fetchone()
        self.assertEqual(user["role"], "patient")
        self.assertIsNotNone(user["patient_id"])

    def test_operator_provisioning_creates_only_a_synthetic_readonly_admin(self):
        visible_inputs = iter(("operator-admin", "VERIFIED"))
        hidden_inputs = iter((
            "710001",
            "810001",
            "Operator-Admin-Password-2026",
            "Operator-Admin-Password-2026",
        ))
        result = local_runtime.provision_admin_account(
            server,
            self.database,
            input_fn=lambda _prompt: next(visible_inputs),
            secret_fn=lambda _prompt: next(hidden_inputs),
        )
        self.assertEqual(result, "ADMIN_PROVISIONED")
        with self.app.app_context(), server.open_database() as connection:
            row = connection.execute("""
                SELECT u.role, u.patient_id, t.telegram_user_id, t.telegram_chat_id
                FROM users AS u
                JOIN telegram_accounts AS t ON t.user_id = u.id
                WHERE u.username = 'operator-admin'
            """).fetchone()
        self.assertEqual(row["role"], "admin")
        self.assertIsNone(row["patient_id"])
        self.assertEqual(row["telegram_user_id"], 710001)
        self.assertEqual(row["telegram_chat_id"], 810001)

    def test_patient_login_requires_no_otp_and_cannot_access_admin_data(self):
        client = self.app.test_client()
        response = self._patient_login(client)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["user"]["role"], "patient")
        forbidden = client.get("/api/admin/measurements")
        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(forbidden.get_json()["error"], "admin_authorization_required")

    def test_admin_password_alone_does_not_establish_authenticated_session(self):
        client = self.app.test_client()
        self._begin_admin_login(client)
        session_response = client.get("/api/auth/session")
        self.assertFalse(session_response.get_json()["authenticated"])
        self.assertEqual(client.get("/admin").status_code, 401)
        self.assertEqual(client.get("/api/admin/users").status_code, 401)

    def test_verified_admin_can_read_users_and_cross_user_measurements(self):
        client = self.app.test_client()
        self._complete_admin_login(client)
        users_response = client.get("/api/admin/users")
        measurements_response = client.get("/api/admin/measurements?limit=10")
        self.assertEqual(users_response.status_code, 200)
        self.assertEqual(measurements_response.status_code, 200)
        self.assertEqual(
            {item["username"] for item in users_response.get_json()["users"]},
            {"patient-one", "patient-two"},
        )
        measurements = measurements_response.get_json()["measurements"]
        self.assertEqual({item["username"] for item in measurements}, {
            "patient-one", "patient-two"
        })
        self.assertTrue(all(item["session_id"] is not None for item in measurements))

    def test_admin_measurement_filters_and_pagination_are_read_only(self):
        client = self.app.test_client()
        self._complete_admin_login(client)
        response = client.get(
            f"/api/admin/measurements?user_id={self.patient_user_ids[0]}&page=1&limit=1"
        )
        self.assertEqual(response.status_code, 200)
        payload = response.get_json()
        self.assertEqual(payload["pagination"]["total"], 1)
        self.assertEqual(payload["measurements"][0]["username"], "patient-one")
        with self.app.app_context(), server.open_database() as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM measurements"
            ).fetchone()[0], 2)

    def test_legacy_admin_write_endpoints_remain_disabled(self):
        client = self.app.test_client()
        self._complete_admin_login(client)
        for path in (
            "/api/admin/patients",
            "/api/admin/users",
            "/api/admin/measurement-sessions/start",
            "/api/admin/measurement-sessions/1/end",
        ):
            with self.subTest(path=path):
                response = self._post(client, path, {})
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.get_json()["error"], "not_found")
        public_registration = self._post(
            client,
            "/api/auth/register",
            {
                "username": "admin-created-user",
                "password": "Admin-Cannot-Create-Users-2026",
                "password_confirmation": "Admin-Cannot-Create-Users-2026",
            },
        )
        self.assertEqual(public_registration.status_code, 403)
        with self.app.app_context(), server.open_database() as connection:
            created = connection.execute(
                "SELECT 1 FROM users WHERE username = 'admin-created-user'"
            ).fetchone()
        self.assertIsNone(created)

    def test_admin_otp_is_single_use_and_logout_revokes_access(self):
        client = self.app.test_client()
        otp = self._complete_admin_login(client)
        replay = self._post(client, "/api/auth/admin-otp/verify", {"otp": otp})
        self.assertEqual(replay.status_code, 400)
        self.assertEqual(replay.get_json()["error"], "admin_login_challenge_not_found")
        logout = self._post(client, "/api/auth/logout", {})
        self.assertEqual(logout.status_code, 200)
        self.assertEqual(client.get("/api/admin/users").status_code, 401)

    def test_admin_otp_expiry_fails_closed(self):
        client = self.app.test_client()
        otp = self._begin_admin_login(client)
        with self.app.app_context(), server.open_database() as connection:
            connection.execute(
                "UPDATE admin_login_challenges SET otp_expires_at = ?",
                ((server.utc_now() - timedelta(seconds=1)).isoformat(),),
            )
        response = self._post(client, "/api/auth/admin-otp/verify", {"otp": otp})
        self.assertEqual(response.status_code, 410)
        self.assertEqual(response.get_json()["error"], "admin_otp_expired")
        self.assertEqual(client.get("/api/admin/users").status_code, 401)

    def test_admin_otp_attempt_limit_fails_closed(self):
        client = self.app.test_client()
        self._begin_admin_login(client)
        for expected_status in (400, 400, 423):
            response = self._post(
                client, "/api/auth/admin-otp/verify", {"otp": "000000"}
            )
            self.assertEqual(response.status_code, expected_status)
        self.assertEqual(response.get_json()["error"], "admin_otp_locked")
        self.assertEqual(client.get("/api/admin/measurements").status_code, 401)

    def test_telegram_failure_does_not_persist_challenge_or_authenticate_admin(self):
        client = self.app.test_client()
        with patch.object(
            server,
            "send_telegram_message",
            side_effect=server.TelegramDeliveryFailed(),
        ):
            response = self._post(
                client,
                "/api/auth/login",
                {"username": "readonly-admin", "password": self.ADMIN_PASSWORD},
            )
        self.assertEqual(response.status_code, 502)
        with self.app.app_context(), server.open_database() as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM admin_login_challenges"
            ).fetchone()[0]
        self.assertEqual(count, 0)
        self.assertFalse(client.get("/api/auth/session").get_json()["authenticated"])

    def test_existing_patient_measurement_endpoint_remains_owner_scoped(self):
        client = self.app.test_client()
        self.assertEqual(self._patient_login(client).status_code, 200)
        response = client.get("/api/measurements?limit=100")
        self.assertEqual(response.status_code, 200)
        measurements = response.get_json()
        self.assertEqual(len(measurements), 1)
        self.assertEqual(measurements[0]["bpm"], 71)
        self.assertEqual(measurements[0]["device_id"], "synthetic-device-1")


if __name__ == "__main__":
    unittest.main()
