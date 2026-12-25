import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path

from werkzeug.security import generate_password_hash

from server import create_app, open_database, utc_now


class EmailOtpTest(unittest.TestCase):
    PASSWORD = "SecurePassword123"
    OTP_SECRET = "test-only-email-otp-hmac-secret"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "email-otp.db"
        self.sent_messages = []
        self.app = self.create_test_app(self.database)
        self.client = self.app.test_client()

    def tearDown(self):
        self.temporary_directory.cleanup()

    def create_test_app(self, database, sender=None, **overrides):
        if sender is None:
            sender = lambda email, otp: self.sent_messages.append((email, otp))
        config = {
            "TESTING": True,
            "SECRET_KEY": "test-only-email-session-secret",
            "DATABASE": database,
            "WTF_CSRF_ENABLED": False,
            "RATELIMIT_ENABLED": False,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
            "REGISTRATION_VERIFICATION_CHANNEL": "email",
            "EMAIL_OTP_SENDER": sender,
            "OTP_HMAC_SECRET": self.OTP_SECRET,
        }
        config.update(overrides)
        return create_app(config)

    def register(self, username="email-user", email="Person@Example.COM", client=None):
        active_client = client or self.client
        response = active_client.post("/api/auth/register", json={
            "username": username,
            "email": email,
            "password": self.PASSWORD,
            "password_confirmation": self.PASSWORD,
        })
        self.assertEqual(response.status_code, 202)
        return response.get_json()["registration_id"]

    def send_otp(self, registration_id, client=None):
        active_client = client or self.client
        return active_client.post(
            f"/api/auth/registration/{registration_id}/otp/send", json={}
        )

    def verify(self, registration_id, otp, client=None):
        active_client = client or self.client
        return active_client.post(
            f"/api/auth/registration/{registration_id}/otp/verify",
            json={"otp": otp},
        )

    def prepare_otp(self, username="email-user", email="Person@Example.COM"):
        registration_id = self.register(username, email)
        response = self.send_otp(registration_id)
        self.assertEqual(response.status_code, 200)
        return registration_id, self.sent_messages[-1][1]

    def test_email_otp_activates_user_with_normalized_email_and_password_login(self):
        registration_id, otp = self.prepare_otp()
        self.assertRegex(otp, r"^\d{6}$")
        self.assertEqual(self.sent_messages[-1][0], "person@example.com")
        activated = self.verify(registration_id, otp)
        self.assertEqual(activated.status_code, 201)
        self.assertNotIn("otp", activated.get_json())

        with self.app.app_context(), open_database() as connection:
            pending = connection.execute("""
                SELECT status, consumed_at, otp_used_at, otp_digest
                FROM pending_registrations WHERE id = ?
            """, (registration_id,)).fetchone()
            user = connection.execute("""
                SELECT email, patient_id FROM users WHERE username = 'email-user'
            """).fetchone()
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM telegram_accounts"
            ).fetchone()[0], 0)
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM devices"
            ).fetchone()[0], 0)
        self.assertEqual(pending["status"], "verified")
        self.assertIsNotNone(pending["consumed_at"])
        self.assertIsNotNone(pending["otp_used_at"])
        self.assertIsNone(pending["otp_digest"])
        self.assertEqual(user["email"], "person@example.com")
        self.assertIsNotNone(user["patient_id"])

        login = self.client.post("/api/auth/login", json={
            "username": "email-user", "password": self.PASSWORD,
        })
        self.assertEqual(login.status_code, 200)

    def test_digest_is_hmac_and_plaintext_is_not_returned_or_stored(self):
        registration_id, otp = self.prepare_otp()
        response = self.send_otp(registration_id)
        self.assertEqual(response.status_code, 429)
        self.assertNotIn(otp, str(response.get_json()))
        with self.app.app_context(), open_database() as connection:
            row = connection.execute("""
                SELECT otp_digest FROM pending_registrations WHERE id = ?
            """, (registration_id,)).fetchone()
        self.assertEqual(len(row["otp_digest"]), 64)
        self.assertNotEqual(row["otp_digest"], otp)
        self.assertNotIn(otp, row["otp_digest"])

    def test_wrong_expired_locked_and_used_otp_are_rejected(self):
        registration_id, otp = self.prepare_otp()
        wrong = "000000" if otp != "000000" else "111111"
        for _ in range(4):
            self.assertEqual(self.verify(registration_id, wrong).status_code, 400)
        self.assertEqual(self.verify(registration_id, wrong).status_code, 423)
        self.assertEqual(self.verify(registration_id, otp).status_code, 423)

        second_id, second_otp = self.prepare_otp(
            "expired-user", "expired@example.com"
        )
        with self.app.app_context(), open_database() as connection:
            connection.execute(
                "UPDATE pending_registrations SET otp_expires_at = ? WHERE id = ?",
                ((utc_now() - timedelta(seconds=1)).isoformat(), second_id),
            )
        self.assertEqual(self.verify(second_id, second_otp).status_code, 410)

        third_id, third_otp = self.prepare_otp("used-user", "used@example.com")
        self.assertEqual(self.verify(third_id, third_otp).status_code, 201)
        self.assertEqual(self.verify(third_id, third_otp).status_code, 404)

    def test_resend_cooldown_and_new_code_invalidates_old_code(self):
        registration_id, first_otp = self.prepare_otp()
        self.assertEqual(self.send_otp(registration_id).status_code, 429)
        with self.app.app_context(), open_database() as connection:
            connection.execute(
                "UPDATE pending_registrations SET resend_available_at = ? WHERE id = ?",
                ((utc_now() - timedelta(seconds=1)).isoformat(), registration_id),
            )
        self.assertEqual(self.send_otp(registration_id).status_code, 200)
        second_otp = self.sent_messages[-1][1]
        self.assertEqual(self.verify(registration_id, first_otp).status_code, 400)
        self.assertEqual(self.verify(registration_id, second_otp).status_code, 201)

    def test_sender_failure_rolls_back_otp_state(self):
        failing_database = Path(self.temporary_directory.name) / "email-fail.db"
        def fail_sender(_email, _otp):
            raise RuntimeError("mock SMTP failure")
        app = self.create_test_app(failing_database, sender=fail_sender)
        client = app.test_client()
        registration_id = self.register(
            "sender-fail", "sender-fail@example.com", client
        )
        response = self.send_otp(registration_id, client)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json(), {"error": "email_delivery_failed"})
        with app.app_context(), open_database() as connection:
            row = connection.execute("""
                SELECT otp_digest, otp_send_count, resend_available_at
                FROM pending_registrations WHERE id = ?
            """, (registration_id,)).fetchone()
        self.assertIsNone(row["otp_digest"])
        self.assertEqual(row["otp_send_count"], 0)
        self.assertIsNone(row["resend_available_at"])

    def test_cross_browser_cannot_send_or_verify_otp(self):
        registration_id, otp = self.prepare_otp()
        other = self.app.test_client()
        self.assertEqual(self.send_otp(registration_id, other).status_code, 404)
        self.assertEqual(self.verify(registration_id, otp, other).status_code, 404)

    def test_email_conflict_rolls_back_activation_transaction(self):
        registration_id, otp = self.prepare_otp(
            "conflict-user", "conflict@example.com"
        )
        now = utc_now().isoformat()
        with self.app.app_context(), open_database() as connection:
            patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('EMAIL-CONFLICT', 'Existing Email', ?)
            """, (now,))
            user = connection.execute("""
                INSERT INTO users (
                    username, email, password_hash, role, is_active,
                    created_at, patient_id
                ) VALUES ('existing-email', 'conflict@example.com', ?,
                          'patient', 1, ?, ?)
            """, (
                generate_password_hash("ExistingPassword123", method="scrypt"),
                now, patient.lastrowid,
            ))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (user.lastrowid, patient.lastrowid),
            )
            patient_count = connection.execute(
                "SELECT COUNT(*) FROM patients"
            ).fetchone()[0]
        self.assertEqual(self.verify(registration_id, otp).status_code, 409)
        with self.app.app_context(), open_database() as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM patients"
            ).fetchone()[0], patient_count)
            self.assertEqual(connection.execute(
                "SELECT status FROM pending_registrations WHERE id = ?",
                (registration_id,),
            ).fetchone()[0], "pending")

    def test_concurrent_verification_creates_exactly_one_account(self):
        registration_id, otp = self.prepare_otp(
            "concurrent-email", "concurrent@example.com"
        )
        with self.client.session_transaction() as owner_session:
            claims = dict(owner_session["pending_registration_claims"])

        def verify_once(_index):
            client = self.app.test_client()
            with client.session_transaction() as copied_session:
                copied_session["pending_registration_claims"] = claims
            return self.verify(registration_id, otp, client).status_code

        with ThreadPoolExecutor(max_workers=2) as executor:
            statuses = list(executor.map(verify_once, range(2)))
        self.assertEqual(statuses.count(201), 1)
        with self.app.app_context(), open_database() as connection:
            self.assertEqual(connection.execute("""
                SELECT COUNT(*) FROM users WHERE email = 'concurrent@example.com'
            """).fetchone()[0], 1)
            self.assertEqual(connection.execute("""
                SELECT COUNT(*) FROM patients WHERE full_name = 'concurrent-email'
            """).fetchone()[0], 1)

    def test_otp_send_requires_csrf_when_enabled(self):
        csrf_database = Path(self.temporary_directory.name) / "email-csrf.db"
        app = self.create_test_app(
            csrf_database, WTF_CSRF_ENABLED=True, RATELIMIT_ENABLED=False
        )
        client = app.test_client()
        token = client.get("/api/auth/csrf").get_json()["csrf_token"]
        response = client.post("/api/auth/register", json={
            "username": "csrf-email",
            "email": "csrf-email@example.com",
            "password": self.PASSWORD,
            "password_confirmation": self.PASSWORD,
        }, headers={"X-CSRFToken": token})
        registration_id = response.get_json()["registration_id"]
        missing = client.post(
            f"/api/auth/registration/{registration_id}/otp/send", json={}
        )
        self.assertEqual(missing.status_code, 400)
        accepted = client.post(
            f"/api/auth/registration/{registration_id}/otp/send",
            json={}, headers={"X-CSRFToken": token},
        )
        self.assertEqual(accepted.status_code, 200)


if __name__ == "__main__":
    unittest.main()
