import tempfile
import unittest
from pathlib import Path

from werkzeug.security import check_password_hash, generate_password_hash

from server import create_app, open_database, utc_now


class RegistrationTest(unittest.TestCase):
    VALID_PASSWORD = "SecurePassword123"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "registration.db"
        self.app = self.create_test_app(
            self.database,
            WTF_CSRF_ENABLED=False,
            RATELIMIT_ENABLED=False,
        )
        self.client = self.app.test_client()

    def tearDown(self):
        self.temporary_directory.cleanup()

    @staticmethod
    def create_test_app(database, **overrides):
        config = {
            "TESTING": True,
            "SECRET_KEY": "test-only-registration-secret",
            "DATABASE": database,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
        }
        config.update(overrides)
        return create_app(config)

    def register(
        self, username="new-user", email=None,
        password=None, confirmation=None, client=None
    ):
        password = password if password is not None else self.VALID_PASSWORD
        confirmation = password if confirmation is None else confirmation
        payload = {
            "username": username,
            "password": password,
            "password_confirmation": confirmation,
        }
        if email is not None:
            payload["email"] = email
        return (client or self.client).post("/api/auth/register", json=payload)

    def test_valid_registration_is_pending_and_never_stores_plaintext(self):
        response = self.register()
        self.assertEqual(response.status_code, 202)
        self.assertEqual(response.get_json()["status"], "pending_telegram_verification")
        self.assertEqual(response.get_json()["next_step"], "telegram_otp_required")
        self.assertNotIn("password", response.get_json())
        self.assertNotIn("link_token", response.get_json())

        with self.app.app_context(), open_database() as connection:
            pending = connection.execute("""
                SELECT id, username, email, verification_channel, password_hash,
                       link_token_hash, status,
                       telegram_user_id, telegram_chat_id
                FROM pending_registrations
            """).fetchone()
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM users").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM patients").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM devices").fetchone()[0], 0)

        self.assertEqual(pending["username"], "new-user")
        self.assertIsNone(pending["email"])
        self.assertEqual(pending["verification_channel"], "telegram")
        self.assertNotEqual(pending["password_hash"], self.VALID_PASSWORD)
        self.assertNotIn(self.VALID_PASSWORD, pending["password_hash"])
        self.assertTrue(check_password_hash(pending["password_hash"], self.VALID_PASSWORD))
        self.assertEqual(len(pending["link_token_hash"]), 64)
        self.assertEqual(pending["status"], "pending")
        self.assertIsNone(pending["telegram_user_id"])
        self.assertIsNone(pending["telegram_chat_id"])

    def test_pending_registration_cannot_login_or_access_dashboard(self):
        self.assertEqual(self.register().status_code, 202)
        login = self.client.post("/api/auth/login", json={
            "username": "new-user",
            "password": self.VALID_PASSWORD,
        })
        self.assertEqual(login.status_code, 401)
        self.assertEqual(login.get_json()["error"], "invalid_credentials")
        dashboard = self.client.get("/dashboard")
        self.assertEqual(dashboard.status_code, 302)
        self.assertTrue(dashboard.location.endswith("/login"))

    def test_duplicate_pending_username_is_rejected_case_insensitively(self):
        self.assertEqual(self.register(
            username="Duplicate.User", email="first@example.com"
        ).status_code, 202)
        duplicate = self.register(
            username="duplicate.user", email="second@example.com"
        )
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(duplicate.get_json(), {"error": "username_unavailable"})
        with self.app.app_context(), open_database() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM pending_registrations").fetchone()[0],
                1,
            )

    def test_existing_active_username_is_rejected_case_insensitively(self):
        now = utc_now().isoformat()
        with self.app.app_context(), open_database() as connection:
            patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('EXISTING', 'Existing User', ?)
            """, (now,))
            user = connection.execute("""
                INSERT INTO users
                    (username, password_hash, role, is_active, created_at, patient_id)
                VALUES ('Existing.User', ?, 'patient', 1, ?, ?)
            """, (
                generate_password_hash("ExistingPassword123", method="scrypt"),
                now,
                patient.lastrowid,
            ))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (user.lastrowid, patient.lastrowid),
            )

        duplicate = self.register(username="existing.user")
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(duplicate.get_json(), {"error": "username_unavailable"})

    def test_email_is_normalized_and_duplicate_pending_email_is_rejected(self):
        email_database = Path(self.temporary_directory.name) / "email-compat.db"
        email_app = self.create_test_app(
            email_database,
            WTF_CSRF_ENABLED=False,
            RATELIMIT_ENABLED=False,
            REGISTRATION_VERIFICATION_CHANNEL="email",
        )
        client = email_app.test_client()
        accepted = self.register(
            username="email-first", email="  Person@Example.COM  ", client=client
        )
        self.assertEqual(accepted.status_code, 202)
        duplicate = self.register(
            username="email-second", email="person@example.com", client=client
        )
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(duplicate.get_json(), {"error": "email_unavailable"})
        with email_app.app_context(), open_database() as connection:
            row = connection.execute(
                "SELECT email FROM pending_registrations"
            ).fetchone()
        self.assertEqual(row["email"], "person@example.com")

    def test_existing_active_email_is_rejected_case_insensitively(self):
        email_database = Path(self.temporary_directory.name) / "active-email-compat.db"
        email_app = self.create_test_app(
            email_database,
            WTF_CSRF_ENABLED=False,
            RATELIMIT_ENABLED=False,
            REGISTRATION_VERIFICATION_CHANNEL="email",
        )
        client = email_app.test_client()
        now = utc_now().isoformat()
        with email_app.app_context(), open_database() as connection:
            patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('EMAIL-OWNER', 'Email Owner', ?)
            """, (now,))
            user = connection.execute("""
                INSERT INTO users (
                    username, email, password_hash, role, is_active,
                    created_at, patient_id
                ) VALUES ('email-owner', 'Owner@Example.COM', ?,
                          'patient', 1, ?, ?)
            """, (
                generate_password_hash("ExistingPassword123", method="scrypt"),
                now, patient.lastrowid,
            ))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (user.lastrowid, patient.lastrowid),
            )

        duplicate = self.register(
            username="different-user", email="owner@example.com", client=client
        )
        self.assertEqual(duplicate.status_code, 409)
        self.assertEqual(duplicate.get_json(), {"error": "email_unavailable"})

    def test_invalid_registration_payloads_create_no_pending_rows(self):
        cases = (
            ({"username": "ab", "email": "valid@example.com", "password": self.VALID_PASSWORD,
              "password_confirmation": self.VALID_PASSWORD}, "invalid_username"),
            ({"username": "invalid space", "email": "valid@example.com", "password": self.VALID_PASSWORD,
              "password_confirmation": self.VALID_PASSWORD}, "invalid_username"),
            ({"username": "valid-user", "email": "valid@example.com", "password": "Short12",
              "password_confirmation": "Short12"}, "invalid_password"),
            ({"username": "valid-user", "email": "valid@example.com", "password": "password",
              "password_confirmation": "password"}, "invalid_password"),
            ({"username": "valid-user", "email": "valid@example.com", "password": "aaaaaaaa",
              "password_confirmation": "aaaaaaaa"}, "invalid_password"),
            ({"username": "sameusername123", "email": "valid@example.com", "password": "sameusername123",
              "password_confirmation": "sameusername123"}, "invalid_password"),
            ({"username": "valid-user", "email": "valid@example.com", "password": self.VALID_PASSWORD,
              "password_confirmation": "DifferentPassword123"}, "passwords_do_not_match"),
            ({"username": "valid-user", "email": "valid@example.com", "password": self.VALID_PASSWORD}, "invalid_payload"),
            ({"username": "valid-user", "email": "valid@example.com", "password": "x" * 129,
              "password_confirmation": "x" * 129}, "invalid_password"),
        )
        for payload, expected_error in cases:
            with self.subTest(expected_error=expected_error, payload=payload):
                response = self.client.post("/api/auth/register", json=payload)
                self.assertEqual(response.status_code, 400)
                self.assertEqual(response.get_json()["error"], expected_error)

        with self.app.app_context(), open_database() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM pending_registrations").fetchone()[0],
                0,
            )

    def test_simple_non_common_passwords_are_accepted(self):
        cases = (
            ("letters-user", "letters@example.com", "lowercase"),
            ("digits-user", "digits@example.com", "73918462"),
            ("spaces-user", "spaces@example.com", "two words"),
        )
        for username, email, password in cases:
            with self.subTest(password=password):
                response = self.register(
                    username=username, email=email,
                    password=password, confirmation=password,
                )
                self.assertEqual(response.status_code, 202)

    def test_registration_page_and_script_expose_client_side_rules(self):
        page = self.client.get("/register").get_data(as_text=True)
        self.assertIn('minlength="8"', page)
        self.assertIn("Không bắt buộc chữ hoa, chữ số hoặc ký tự đặc biệt", page)
        self.assertNotIn('name="email"', page)
        self.assertIn("Liên kết Telegram", page)
        script_response = self.client.get("/static/app.js")
        script = script_response.get_data(as_text=True)
        script_response.close()
        self.assertIn("function registrationPasswordError", script)
        self.assertIn('response.headers.get("Retry-After")', script)

    def test_registration_resumes_telegram_status_without_duplicate_otp_send(self):
        script_response = self.client.get("/static/app.js")
        script = script_response.get_data(as_text=True)
        script_response.close()
        self.assertIn(
            'window.addEventListener("pageshow", handleRegistrationPageActive)',
            script,
        )
        self.assertIn(
            'window.addEventListener("focus", handleRegistrationPageActive)',
            script,
        )
        self.assertIn(
            'document.addEventListener("visibilitychange", handleRegistrationVisibility)',
            script,
        )
        self.assertIn("statusCheckInFlight", script)
        self.assertIn("statusCheckQueued", script)
        self.assertIn("otpAutoSendAttempted", script)
        self.assertIn("void sendOtp()", script)
        self.assertIn("stopRegistrationLifecycle()", script)

    def test_registration_requires_csrf_when_protection_is_enabled(self):
        csrf_database = Path(self.temporary_directory.name) / "csrf.db"
        csrf_app = self.create_test_app(
            csrf_database,
            WTF_CSRF_ENABLED=True,
            RATELIMIT_ENABLED=False,
        )
        client = csrf_app.test_client()
        payload = {
            "username": "csrf-user",
            "email": "csrf-user@example.com",
            "password": self.VALID_PASSWORD,
            "password_confirmation": self.VALID_PASSWORD,
        }
        missing = client.post("/api/auth/register", json=payload)
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(missing.get_json()["error"], "csrf_failed")

        token = client.get("/api/auth/csrf").get_json()["csrf_token"]
        accepted = client.post(
            "/api/auth/register",
            json=payload,
            headers={"X-CSRFToken": token},
        )
        self.assertEqual(accepted.status_code, 202)

    def test_registration_rate_limit_blocks_bulk_creation(self):
        rate_database = Path(self.temporary_directory.name) / "rate-limit.db"
        rate_app = self.create_test_app(
            rate_database,
            WTF_CSRF_ENABLED=False,
            RATELIMIT_ENABLED=True,
            RATELIMIT_STORAGE_URI="memory://",
        )
        client = rate_app.test_client()
        for index in range(5):
            invalid = client.post("/api/auth/register", json={
                "username": f"invalid-rate-{index}",
                "email": f"invalid-rate-{index}@example.com",
                "password": "short",
                "password_confirmation": "short",
            })
            self.assertEqual(invalid.status_code, 400)
        for index in range(3):
            response = client.post("/api/auth/register", json={
                "username": f"rate-user-{index}",
                "email": f"rate-user-{index}@example.com",
                "password": self.VALID_PASSWORD,
                "password_confirmation": self.VALID_PASSWORD,
            })
            self.assertEqual(response.status_code, 202)

        blocked = client.post("/api/auth/register", json={
            "username": "rate-user-blocked",
            "email": "rate-user-blocked@example.com",
            "password": self.VALID_PASSWORD,
            "password_confirmation": self.VALID_PASSWORD,
        })
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.get_json(), {"error": "too_many_requests"})
        self.assertIsNotNone(blocked.headers.get("Retry-After"))
        with rate_app.app_context(), open_database() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM pending_registrations").fetchone()[0],
                3,
            )

    def test_pending_registration_has_no_device_or_patient_link(self):
        self.assertEqual(self.register(username="isolated-user").status_code, 202)
        with self.app.app_context(), open_database() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM patients").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM devices").fetchone()[0], 0)
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM measurement_sessions").fetchone()[0],
                0,
            )


if __name__ == "__main__":
    unittest.main()
