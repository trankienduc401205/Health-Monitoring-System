import io
import json
import logging
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

from werkzeug.security import generate_password_hash

from server import create_app, open_database, utc_now


class MockTelegramResponse:
    def __init__(self, body, status=200):
        self.body = body
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, _exception_type, _exception, _traceback):
        return False

    def read(self, limit=-1):
        return self.body if limit < 0 else self.body[:limit]


class TelegramOtpTest(unittest.TestCase):
    PASSWORD = "SecurePassword123"
    BOT_USERNAME = "HealthMonitorTestBot"
    WEBHOOK_SECRET = "test_webhook_secret_otp"
    OTP_SECRET = "test-only-otp-hmac-secret"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "telegram-otp.db"
        self.sent_messages = []
        self.identity_sequence = 0
        self.app = self.create_test_app(self.database)
        self.client = self.app.test_client()

    def tearDown(self):
        self.temporary_directory.cleanup()

    def create_test_app(self, database, sender=None, **overrides):
        if sender is None:
            sender = lambda chat_id, text: self.sent_messages.append((chat_id, text))
        config = {
            "TESTING": True,
            "SECRET_KEY": "test-only-otp-session-secret",
            "DATABASE": database,
            "WTF_CSRF_ENABLED": False,
            "RATELIMIT_ENABLED": False,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
            "REGISTRATION_VERIFICATION_CHANNEL": "telegram",
            "TELEGRAM_BOT_TOKEN": "test-bot-token",
            "TELEGRAM_BOT_USERNAME": self.BOT_USERNAME,
            "TELEGRAM_WEBHOOK_SECRET": self.WEBHOOK_SECRET,
            "TELEGRAM_MESSAGE_SENDER": sender,
            "OTP_HMAC_SECRET": self.OTP_SECRET,
        }
        config.update(overrides)
        return create_app(config)

    def register(self, username="otp-user", client=None):
        active_client = client or self.client
        response = active_client.post("/api/auth/register", json={
            "username": username,
            "password": self.PASSWORD,
            "password_confirmation": self.PASSWORD,
        })
        self.assertEqual(response.status_code, 202)
        return response.get_json()["registration_id"]

    def link_telegram(
        self,
        registration_id,
        telegram_user_id=810001,
        telegram_chat_id=810001,
        update_id=2001,
        client=None,
    ):
        active_client = client or self.client
        link = active_client.post(
            f"/api/auth/registration/{registration_id}/telegram-link", json={}
        )
        self.assertEqual(link.status_code, 200)
        token = parse_qs(urlparse(link.get_json()["deep_link"]).query)["start"][0]
        webhook = active_client.post(
            "/api/telegram/webhook",
            headers={"X-Telegram-Bot-Api-Secret-Token": self.WEBHOOK_SECRET},
            json={
                "update_id": update_id,
                "message": {
                    "message_id": 1,
                    "from": {"id": telegram_user_id, "is_bot": False},
                    "chat": {"id": telegram_chat_id, "type": "private"},
                    "text": f"/start {token}",
                },
            },
        )
        self.assertEqual(webhook.status_code, 200)

    def send_otp(self, registration_id, client=None):
        active_client = client or self.client
        response = active_client.post(
            f"/api/auth/registration/{registration_id}/otp/send", json={}
        )
        otp = None
        for _chat_id, text in reversed(self.sent_messages):
            match = re.search(r"\b(\d{6})\b", text)
            if match:
                otp = match.group(1)
                break
        return response, otp

    def prepare_otp(self, username="otp-user"):
        self.identity_sequence += 1
        registration_id = self.register(username=username)
        self.link_telegram(
            registration_id,
            telegram_user_id=810000 + self.identity_sequence,
            telegram_chat_id=810000 + self.identity_sequence,
            update_id=2000 + self.identity_sequence,
        )
        self.sent_messages.clear()
        response, otp = self.send_otp(registration_id)
        self.assertEqual(response.status_code, 200)
        self.assertIsNotNone(otp)
        return registration_id, otp

    def verify(self, registration_id, otp, client=None):
        active_client = client or self.client
        return active_client.post(
            f"/api/auth/registration/{registration_id}/otp/verify",
            json={"otp": otp},
        )

    def test_valid_otp_activates_account_and_supports_password_login(self):
        registration_id, otp = self.prepare_otp()
        self.assertRegex(otp, r"^\d{6}$")
        activated = self.verify(registration_id, otp)
        self.assertEqual(activated.status_code, 201)
        self.assertEqual(activated.get_json()["status"], "account_activated")
        self.assertNotIn("otp", activated.get_json())

        with self.app.app_context(), open_database() as connection:
            pending = connection.execute("""
                SELECT status, consumed_at, otp_used_at, otp_digest
                FROM pending_registrations WHERE id = ?
            """, (registration_id,)).fetchone()
            user = connection.execute("""
                SELECT id, username, patient_id, is_active FROM users
            """).fetchone()
            patient = connection.execute("""
                SELECT id, account_id FROM patients
            """).fetchone()
            telegram = connection.execute("""
                SELECT user_id, telegram_user_id, telegram_chat_id
                FROM telegram_accounts
            """).fetchone()
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM devices").fetchone()[0], 0)
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM measurement_sessions").fetchone()[0],
                0,
            )
        self.assertEqual(pending["status"], "verified")
        self.assertIsNotNone(pending["consumed_at"])
        self.assertIsNotNone(pending["otp_used_at"])
        self.assertIsNone(pending["otp_digest"])
        self.assertEqual(user["username"], "otp-user")
        self.assertEqual(user["is_active"], 1)
        self.assertEqual(user["patient_id"], patient["id"])
        self.assertEqual(patient["account_id"], user["id"])
        self.assertEqual(telegram["user_id"], user["id"])

        login = self.client.post("/api/auth/login", json={
            "username": "otp-user",
            "password": self.PASSWORD,
        })
        self.assertEqual(login.status_code, 200)

    def test_otp_digest_is_hmac_and_plaintext_never_returns_from_api(self):
        registration_id, otp = self.prepare_otp()
        with self.app.app_context(), open_database() as connection:
            row = connection.execute("""
                SELECT otp_digest, otp_send_count, otp_attempt_count
                FROM pending_registrations WHERE id = ?
            """, (registration_id,)).fetchone()
        self.assertEqual(len(row["otp_digest"]), 64)
        self.assertNotEqual(row["otp_digest"], otp)
        self.assertNotIn(otp, row["otp_digest"])
        self.assertEqual(row["otp_send_count"], 1)
        self.assertEqual(row["otp_attempt_count"], 0)

    def test_wrong_expired_locked_and_used_otp_are_rejected(self):
        registration_id, otp = self.prepare_otp()
        for attempt in range(4):
            wrong = self.verify(registration_id, "000000" if otp != "000000" else "111111")
            self.assertEqual(wrong.status_code, 400, attempt)
            self.assertEqual(wrong.get_json()["attempts_remaining"], 4 - attempt)
        locked = self.verify(registration_id, "000000" if otp != "000000" else "111111")
        self.assertEqual(locked.status_code, 423)
        self.assertEqual(self.verify(registration_id, otp).status_code, 423)

        other_id, other_otp = self.prepare_otp(username="expired-otp-user")
        with self.app.app_context(), open_database() as connection:
            connection.execute(
                "UPDATE pending_registrations SET otp_expires_at = ? WHERE id = ?",
                ((utc_now() - timedelta(seconds=1)).isoformat(), other_id),
            )
        self.assertEqual(self.verify(other_id, other_otp).status_code, 410)

        used_id, used_otp = self.prepare_otp(username="used-otp-user")
        self.assertEqual(self.verify(used_id, used_otp).status_code, 201)
        with self.app.app_context(), open_database() as connection:
            used_at = connection.execute(
                "SELECT otp_used_at FROM pending_registrations WHERE id = ?",
                (used_id,),
            ).fetchone()[0]
        self.assertIsNotNone(used_at)
        self.assertNotEqual(self.verify(used_id, used_otp).status_code, 201)

    def test_resend_cooldown_and_new_otp_invalidate_old_otp(self):
        registration_id, first_otp = self.prepare_otp()
        cooldown, _ = self.send_otp(registration_id)
        self.assertEqual(cooldown.status_code, 429)
        self.assertEqual(cooldown.get_json()["error"], "otp_resend_cooldown")

        with self.app.app_context(), open_database() as connection:
            connection.execute(
                "UPDATE pending_registrations SET resend_available_at = ? WHERE id = ?",
                ((utc_now() - timedelta(seconds=1)).isoformat(), registration_id),
            )
        self.sent_messages.clear()
        resent, second_otp = self.send_otp(registration_id)
        self.assertEqual(resent.status_code, 200)
        self.assertIsNotNone(second_otp)
        self.assertEqual(self.verify(registration_id, first_otp).status_code, 400)
        self.assertEqual(self.verify(registration_id, second_otp).status_code, 201)

    def test_send_limit_prevents_telegram_spam(self):
        registration_id, _otp = self.prepare_otp()
        for _ in range(3):
            with self.app.app_context(), open_database() as connection:
                connection.execute(
                    "UPDATE pending_registrations SET resend_available_at = ? WHERE id = ?",
                    ((utc_now() - timedelta(seconds=1)).isoformat(), registration_id),
                )
            self.assertEqual(self.send_otp(registration_id)[0].status_code, 200)
        with self.app.app_context(), open_database() as connection:
            connection.execute(
                "UPDATE pending_registrations SET resend_available_at = ? WHERE id = ?",
                ((utc_now() - timedelta(seconds=1)).isoformat(), registration_id),
            )
        blocked, _ = self.send_otp(registration_id)
        self.assertEqual(blocked.status_code, 429)
        self.assertEqual(blocked.get_json()["error"], "otp_send_limit_reached")

    def test_sender_failure_rolls_back_otp_state(self):
        failing_database = Path(self.temporary_directory.name) / "sender-failure.db"

        def fail_sender(_chat_id, _text):
            raise RuntimeError("simulated Telegram outage")

        failing_app = self.create_test_app(failing_database, sender=fail_sender)
        client = failing_app.test_client()
        registration_id = self.register(username="sender-fail", client=client)
        self.link_telegram(registration_id, update_id=2101, client=client)
        response = client.post(
            f"/api/auth/registration/{registration_id}/otp/send", json={}
        )
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json(), {"error": "telegram_delivery_failed"})
        with failing_app.app_context(), open_database() as connection:
            row = connection.execute("""
                SELECT otp_digest, otp_send_count, otp_expires_at
                FROM pending_registrations WHERE id = ?
            """, (registration_id,)).fetchone()
        self.assertIsNone(row["otp_digest"])
        self.assertEqual(row["otp_send_count"], 0)
        self.assertIsNone(row["otp_expires_at"])

    def assert_telegram_delivery_state_not_persisted(self, app, registration_id):
        with app.app_context(), open_database() as connection:
            row = connection.execute("""
                SELECT otp_digest, otp_send_count, otp_expires_at,
                       resend_available_at, otp_used_at
                FROM pending_registrations WHERE id = ?
            """, (registration_id,)).fetchone()
        self.assertIsNone(row["otp_digest"])
        self.assertEqual(row["otp_send_count"], 0)
        self.assertIsNone(row["otp_expires_at"])
        self.assertIsNone(row["resend_available_at"])
        self.assertIsNone(row["otp_used_at"])

    def prepare_real_sender_request(self, username):
        database = Path(self.temporary_directory.name) / f"{username}.db"
        app = self.create_test_app(database)
        client = app.test_client()
        registration_id = self.register(username=username, client=client)
        self.link_telegram(
            registration_id,
            telegram_user_id=820000 + self.identity_sequence,
            telegram_chat_id=820000 + self.identity_sequence,
            update_id=2200 + self.identity_sequence,
            client=client,
        )
        app.config["TELEGRAM_MESSAGE_SENDER"] = None
        self.sent_messages.clear()
        return app, client, registration_id

    def test_missing_bot_token_fails_closed_without_persisting_otp(self):
        self.identity_sequence += 1
        app, client, registration_id = self.prepare_real_sender_request(
            "missing-token"
        )
        app.config["TELEGRAM_BOT_TOKEN"] = None
        with patch("server.urllib.request.urlopen") as urlopen:
            response = client.post(
                f"/api/auth/registration/{registration_id}/otp/send", json={}
            )
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json(), {"error": "telegram_delivery_failed"})
        urlopen.assert_not_called()
        self.assert_telegram_delivery_state_not_persisted(app, registration_id)

    def test_invalid_telegram_json_fails_without_leaking_or_persisting_otp(self):
        self.identity_sequence += 1
        app, client, registration_id = self.prepare_real_sender_request(
            "invalid-json"
        )
        sensitive_response = b"not-json-with-sensitive-telegram-details"
        log_output = io.StringIO()
        log_handler = logging.StreamHandler(log_output)
        app.logger.addHandler(log_handler)
        with patch(
            "server.urllib.request.urlopen",
            return_value=MockTelegramResponse(sensitive_response),
        ) as urlopen:
            try:
                response = client.post(
                    f"/api/auth/registration/{registration_id}/otp/send", json={}
                )
            finally:
                app.logger.removeHandler(log_handler)
                log_handler.close()
        request_body = json.loads(urlopen.call_args.args[0].data.decode("utf-8"))
        sent_otp = re.search(r"\b\d{6}\b", request_body["text"]).group(0)
        exposed_output = response.get_data(as_text=True) + log_output.getvalue()
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json(), {"error": "telegram_delivery_failed"})
        self.assertNotIn(sensitive_response.decode("ascii"), exposed_output)
        self.assertNotIn(app.config["TELEGRAM_BOT_TOKEN"], exposed_output)
        self.assertNotIn(sent_otp, exposed_output)
        self.assertNotIn(str(request_body["chat_id"]), exposed_output)
        self.assert_telegram_delivery_state_not_persisted(app, registration_id)

    def test_telegram_ok_false_fails_without_persisting_otp(self):
        self.identity_sequence += 1
        app, client, registration_id = self.prepare_real_sender_request("ok-false")
        body = json.dumps({
            "ok": False,
            "description": "sensitive provider response",
        }).encode("utf-8")
        with patch(
            "server.urllib.request.urlopen",
            return_value=MockTelegramResponse(body),
        ):
            response = client.post(
                f"/api/auth/registration/{registration_id}/otp/send", json={}
            )
        self.assertEqual(response.status_code, 502)
        self.assertEqual(response.get_json(), {"error": "telegram_delivery_failed"})
        self.assertNotIn("sensitive provider response", response.get_data(as_text=True))
        self.assert_telegram_delivery_state_not_persisted(app, registration_id)

    def test_telegram_ok_true_persists_otp_state(self):
        self.identity_sequence += 1
        app, client, registration_id = self.prepare_real_sender_request("ok-true")
        with patch(
            "server.urllib.request.urlopen",
            return_value=MockTelegramResponse(b'{"ok":true,"result":{}}'),
        ) as urlopen:
            response = client.post(
                f"/api/auth/registration/{registration_id}/otp/send", json={}
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "otp_sent")
        self.assertNotIn("otp", response.get_json())
        self.assertEqual(urlopen.call_count, 1)
        with app.app_context(), open_database() as connection:
            row = connection.execute("""
                SELECT otp_digest, otp_send_count, otp_expires_at,
                       resend_available_at
                FROM pending_registrations WHERE id = ?
            """, (registration_id,)).fetchone()
        self.assertIsNotNone(row["otp_digest"])
        self.assertEqual(row["otp_send_count"], 1)
        self.assertIsNotNone(row["otp_expires_at"])
        self.assertIsNotNone(row["resend_available_at"])

    def test_cross_browser_session_cannot_control_registration(self):
        registration_id = self.register()
        attacker = self.app.test_client()
        self.assertEqual(
            attacker.post(
                f"/api/auth/registration/{registration_id}/telegram-link", json={}
            ).status_code,
            404,
        )
        self.link_telegram(registration_id)
        self.assertEqual(
            attacker.get(
                f"/api/auth/registration/{registration_id}/telegram-status"
            ).status_code,
            404,
        )
        self.assertEqual(
            attacker.post(
                f"/api/auth/registration/{registration_id}/otp/send", json={}
            ).status_code,
            404,
        )
        self.assertEqual(
            attacker.post(
                f"/api/auth/registration/{registration_id}/otp/verify",
                json={"otp": "123456"},
            ).status_code,
            404,
        )

    def test_concurrent_verification_creates_exactly_one_account(self):
        registration_id, otp = self.prepare_otp()
        with self.client.session_transaction() as owner_session:
            claims = dict(owner_session["pending_registration_claims"])

        def verify_once(_index):
            with self.app.test_client() as client:
                with client.session_transaction() as copied_session:
                    copied_session["pending_registration_claims"] = claims
                return self.verify(registration_id, otp, client=client).status_code

        with ThreadPoolExecutor(max_workers=6) as executor:
            statuses = list(executor.map(verify_once, range(6)))
        self.assertEqual(statuses.count(201), 1)
        self.assertEqual(sum(status != 201 for status in statuses), 5)
        with self.app.app_context(), open_database() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM patients").fetchone()[0], 1)
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM telegram_accounts").fetchone()[0],
                1,
            )

    def test_username_and_telegram_conflicts_do_not_create_partial_accounts(self):
        registration_id, otp = self.prepare_otp(username="conflict-user")
        now = utc_now().isoformat()
        with self.app.app_context(), open_database() as connection:
            patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('CONFLICT', 'Conflict', ?)
            """, (now,))
            user = connection.execute("""
                INSERT INTO users (
                    username, password_hash, role, is_active, created_at, patient_id
                ) VALUES ('conflict-user', ?, 'patient', 1, ?, ?)
            """, (generate_password_hash("OtherPassword123", method="scrypt"), now, patient.lastrowid))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (user.lastrowid, patient.lastrowid),
            )
        conflict = self.verify(registration_id, otp)
        self.assertEqual(conflict.status_code, 409)
        with self.app.app_context(), open_database() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM users").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM patients").fetchone()[0], 1)

        telegram_id, telegram_otp = self.prepare_otp(username="telegram-conflict")
        with self.app.app_context(), open_database() as connection:
            existing_patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('TG-CONFLICT', 'Telegram Conflict', ?)
            """, (now,))
            existing_user = connection.execute("""
                INSERT INTO users (
                    username, password_hash, role, is_active, created_at, patient_id
                ) VALUES ('existing-telegram', ?, 'patient', 1, ?, ?)
            """, (generate_password_hash("OtherPassword456", method="scrypt"), now, existing_patient.lastrowid))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (existing_user.lastrowid, existing_patient.lastrowid),
            )
            pending_identity = connection.execute("""
                SELECT telegram_user_id, telegram_chat_id
                FROM pending_registrations WHERE id = ?
            """, (telegram_id,)).fetchone()
            connection.execute("""
                INSERT INTO telegram_accounts (
                    user_id, telegram_user_id, telegram_chat_id, verified_at
                ) VALUES (?, ?, ?, ?)
            """, (
                existing_user.lastrowid,
                pending_identity["telegram_user_id"],
                pending_identity["telegram_chat_id"],
                now,
            ))
        telegram_conflict = self.verify(telegram_id, telegram_otp)
        self.assertEqual(telegram_conflict.status_code, 409)

    def test_transaction_rolls_back_if_telegram_account_insert_fails(self):
        registration_id, otp = self.prepare_otp(username="rollback-user")
        with self.app.app_context(), open_database() as connection:
            connection.execute("""
                CREATE TRIGGER fail_telegram_account_insert
                BEFORE INSERT ON telegram_accounts
                BEGIN
                    SELECT RAISE(ABORT, 'simulated failure');
                END
            """)
        response = self.verify(registration_id, otp)
        self.assertEqual(response.status_code, 409)
        with self.app.app_context(), open_database() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM users").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM patients").fetchone()[0], 0)
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM telegram_accounts").fetchone()[0],
                0,
            )
            pending = connection.execute("""
                SELECT status, consumed_at, otp_used_at, otp_digest
                FROM pending_registrations WHERE id = ?
            """, (registration_id,)).fetchone()
        self.assertEqual(pending["status"], "pending")
        self.assertIsNone(pending["consumed_at"])
        self.assertIsNone(pending["otp_used_at"])
        self.assertIsNotNone(pending["otp_digest"])


if __name__ == "__main__":
    unittest.main()
