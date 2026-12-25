import hashlib
import re
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from server import create_app, open_database, process_telegram_update, utc_now


class TelegramLinkTest(unittest.TestCase):
    PASSWORD = "SecurePassword123"
    BOT_USERNAME = "HealthMonitorTestBot"
    WEBHOOK_SECRET = "test_webhook_secret_123"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "telegram-link.db"
        self.sent_messages = []
        self.app = self.create_test_app(
            self.database,
            WTF_CSRF_ENABLED=False,
            RATELIMIT_ENABLED=False,
        )
        self.client = self.app.test_client()

    def tearDown(self):
        self.temporary_directory.cleanup()

    def create_test_app(self, database, **overrides):
        config = {
            "TESTING": True,
            "SECRET_KEY": "test-only-telegram-link-secret",
            "DATABASE": database,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
            "REGISTRATION_VERIFICATION_CHANNEL": "telegram",
            "TELEGRAM_BOT_TOKEN": "test-bot-token",
            "TELEGRAM_BOT_USERNAME": self.BOT_USERNAME,
            "TELEGRAM_WEBHOOK_SECRET": self.WEBHOOK_SECRET,
            "TELEGRAM_MESSAGE_SENDER": (
                lambda chat_id, text: self.sent_messages.append((chat_id, text))
            ),
        }
        config.update(overrides)
        return create_app(config)

    def create_pending(self, username="telegram-user", client=None, csrf_token=None):
        active_client = client or self.client
        headers = {"X-CSRFToken": csrf_token} if csrf_token else None
        response = active_client.post(
            "/api/auth/register",
            json={
                "username": username,
                "password": self.PASSWORD,
                "password_confirmation": self.PASSWORD,
            },
            headers=headers,
        )
        self.assertEqual(response.status_code, 202)
        return response.get_json()["registration_id"]

    def create_link(self, registration_id, client=None, csrf_token=None):
        active_client = client or self.client
        headers = {"X-CSRFToken": csrf_token} if csrf_token else None
        response = active_client.post(
            f"/api/auth/registration/{registration_id}/telegram-link",
            json={},
            headers=headers,
        )
        token = None
        if response.status_code == 200 and response.get_json().get("deep_link"):
            token = parse_qs(urlparse(response.get_json()["deep_link"]).query)["start"][0]
        return response, token

    def webhook_payload(
        self,
        token,
        update_id=1001,
        telegram_user_id=700001,
        telegram_chat_id=700001,
        chat_type="private",
    ):
        return {
            "update_id": update_id,
            "message": {
                "message_id": 1,
                "from": {
                    "id": telegram_user_id,
                    "is_bot": False,
                    "first_name": "Test",
                },
                "chat": {
                    "id": telegram_chat_id,
                    "type": chat_type,
                },
                "text": f"/start {token}",
            },
        }

    def post_webhook(self, payload, secret=None, client=None):
        active_client = client or self.client
        headers = {}
        if secret is not None:
            headers["X-Telegram-Bot-Api-Secret-Token"] = secret
        return active_client.post("/api/telegram/webhook", json=payload, headers=headers)

    def test_valid_deep_link_links_private_telegram_identity_once(self):
        registration_id = self.create_pending()
        link_response, token = self.create_link(registration_id)
        self.assertEqual(link_response.status_code, 200)
        self.assertEqual(link_response.get_json()["status"], "telegram_link_ready")
        self.assertTrue(
            link_response.get_json()["deep_link"].startswith(
                f"https://t.me/{self.BOT_USERNAME}?start="
            )
        )
        self.assertRegex(token, r"^[A-Za-z0-9_-]+$")
        self.assertLessEqual(len(token), 64)
        self.assertGreaterEqual(len(token), 32)

        linked = self.post_webhook(
            self.webhook_payload(token), secret=self.WEBHOOK_SECRET
        )
        self.assertEqual(linked.status_code, 200)
        self.assertEqual(linked.get_json(), {"status": "telegram_linked"})

        with self.app.app_context(), open_database() as connection:
            pending = connection.execute("""
                SELECT link_token_hash, link_token_used_at, telegram_user_id,
                       telegram_chat_id, telegram_linked_at, status
                FROM pending_registrations WHERE id = ?
            """, (registration_id,)).fetchone()
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM users").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM patients").fetchone()[0], 0)
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM devices").fetchone()[0], 0)
        self.assertEqual(
            pending["link_token_hash"], hashlib.sha256(token.encode()).hexdigest()
        )
        self.assertNotIn(token, pending["link_token_hash"])
        self.assertIsNotNone(pending["link_token_used_at"])
        self.assertEqual(pending["telegram_user_id"], 700001)
        self.assertEqual(pending["telegram_chat_id"], 700001)
        self.assertIsNotNone(pending["telegram_linked_at"])
        self.assertEqual(pending["status"], "pending")
        self.assertEqual(len(self.sent_messages), 1)

        status = self.client.get(
            f"/api/auth/registration/{registration_id}/telegram-status"
        )
        self.assertEqual(status.get_json(), {"status": "telegram_linked", "linked": True})

    def test_link_rotation_invalidates_previous_token(self):
        registration_id = self.create_pending()
        _, first_token = self.create_link(registration_id)
        _, second_token = self.create_link(registration_id)
        self.assertNotEqual(first_token, second_token)

        old_link = self.post_webhook(
            self.webhook_payload(first_token, update_id=1101),
            secret=self.WEBHOOK_SECRET,
        )
        self.assertEqual(old_link.status_code, 404)
        valid_link = self.post_webhook(
            self.webhook_payload(second_token, update_id=1102),
            secret=self.WEBHOOK_SECRET,
        )
        self.assertEqual(valid_link.status_code, 200)

    def test_wrong_expired_and_used_link_tokens_are_rejected(self):
        registration_id = self.create_pending()
        _, token = self.create_link(registration_id)

        wrong = self.post_webhook(
            self.webhook_payload("A" * 43, update_id=1201),
            secret=self.WEBHOOK_SECRET,
        )
        self.assertEqual(wrong.status_code, 404)

        with self.app.app_context(), open_database() as connection:
            connection.execute("""
                UPDATE pending_registrations SET link_token_expires_at = ? WHERE id = ?
            """, ((utc_now() - timedelta(seconds=1)).isoformat(), registration_id))
        expired = self.post_webhook(
            self.webhook_payload(token, update_id=1202),
            secret=self.WEBHOOK_SECRET,
        )
        self.assertEqual(expired.status_code, 404)

        _, fresh_token = self.create_link(registration_id)
        first_use = self.post_webhook(
            self.webhook_payload(fresh_token, update_id=1203),
            secret=self.WEBHOOK_SECRET,
        )
        self.assertEqual(first_use.status_code, 200)
        reused = self.post_webhook(
            self.webhook_payload(fresh_token, update_id=1204),
            secret=self.WEBHOOK_SECRET,
        )
        self.assertEqual(reused.status_code, 404)

    def test_webhook_requires_exact_secret_and_private_chat(self):
        registration_id = self.create_pending()
        _, token = self.create_link(registration_id)
        payload = self.webhook_payload(token, update_id=1301)
        self.assertEqual(self.post_webhook(payload).status_code, 401)
        self.assertEqual(self.post_webhook(payload, secret="wrong-secret").status_code, 401)

        group_payload = self.webhook_payload(
            token,
            update_id=1302,
            telegram_chat_id=-100123,
            chat_type="group",
        )
        invalid_chat = self.post_webhook(group_payload, secret=self.WEBHOOK_SECRET)
        self.assertEqual(invalid_chat.status_code, 200)
        self.assertEqual(invalid_chat.get_json(), {"status": "ignored_message"})
        with self.app.app_context(), open_database() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM telegram_webhook_updates").fetchone()[0],
                1,
            )

    def test_unsupported_updates_are_acknowledged_without_linking(self):
        updates = (
            {
                "update_id": 1351,
                "my_chat_member": {"new_chat_member": {"status": "member"}},
            },
            {
                "update_id": 1352,
                "callback_query": {"data": "not-used-by-registration"},
            },
        )
        for payload in updates:
            with self.subTest(update_type=next(key for key in payload if key != "update_id")):
                response = self.post_webhook(payload, secret=self.WEBHOOK_SECRET)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json(), {"status": "ignored_update"})
        with self.app.app_context(), open_database() as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM telegram_webhook_updates").fetchone()[0],
                2,
            )

    def test_shared_processor_links_without_webhook_transport_duplication(self):
        registration_id = self.create_pending(username="shared-processor-user")
        _, token = self.create_link(registration_id)
        payload = self.webhook_payload(token, update_id=1353)
        with self.app.app_context():
            result, status = process_telegram_update(payload)
        self.assertEqual(status, 200)
        self.assertEqual(result, {"status": "telegram_linked"})
        with self.app.app_context(), open_database() as connection:
            pending = connection.execute("""
                SELECT telegram_user_id, telegram_chat_id, telegram_linked_at,
                       link_token_used_at
                FROM pending_registrations WHERE id = ?
            """, (registration_id,)).fetchone()
        self.assertEqual(pending["telegram_user_id"], 700001)
        self.assertEqual(pending["telegram_chat_id"], 700001)
        self.assertIsNotNone(pending["telegram_linked_at"])
        self.assertIsNotNone(pending["link_token_used_at"])

    def test_unrelated_and_non_actionable_messages_are_acknowledged(self):
        messages = ("Hello", "/start", "/start bad!token")
        for index, text in enumerate(messages):
            with self.subTest(text_kind=index):
                payload = self.webhook_payload("A" * 43, update_id=1360 + index)
                payload["message"]["text"] = text
                response = self.post_webhook(payload, secret=self.WEBHOOK_SECRET)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.get_json(), {"status": "ignored_message"})
        no_text = self.webhook_payload("A" * 43, update_id=1369)
        no_text["message"].pop("text")
        response = self.post_webhook(no_text, secret=self.WEBHOOK_SECRET)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json(), {"status": "ignored_message"})

    def test_malformed_json_still_returns_bad_request(self):
        response = self.client.post(
            "/api/telegram/webhook",
            data=b"{",
            content_type="application/json",
            headers={
                "X-Telegram-Bot-Api-Secret-Token": self.WEBHOOK_SECRET,
            },
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(), {"error": "invalid_telegram_update"})

    def test_diagnostic_logs_do_not_leak_sensitive_values(self):
        registration_id = self.create_pending(username="safe-log-user")
        _, token = self.create_link(registration_id)
        payload = self.webhook_payload(
            token,
            update_id=1371,
            telegram_user_id=987654321,
            telegram_chat_id=987654321,
        )
        with self.assertLogs(self.app.logger.name, level="INFO") as captured:
            response = self.post_webhook(
                payload, secret=self.WEBHOOK_SECRET,
            )
        self.assertEqual(response.status_code, 200)
        output = "\n".join(captured.output)
        self.assertIn("reason=linked", output)
        self.assertIn("update_type=message", output)
        self.assertIn("status=200", output)
        for sensitive in (
            token,
            self.WEBHOOK_SECRET,
            str(payload["message"]["chat"]["id"]),
            str(payload["message"]["from"]["id"]),
            payload["message"]["text"],
            registration_id,
            "safe-log-user",
        ):
            self.assertNotIn(sensitive, output)

    def test_update_id_replay_is_idempotently_ignored(self):
        registration_id = self.create_pending()
        _, token = self.create_link(registration_id)
        payload = self.webhook_payload(token, update_id=1401)
        first = self.post_webhook(payload, secret=self.WEBHOOK_SECRET)
        replay = self.post_webhook(payload, secret=self.WEBHOOK_SECRET)
        self.assertEqual(first.status_code, 200)
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.get_json(), {"status": "duplicate_update"})
        self.assertEqual(len(self.sent_messages), 1)

    def test_one_telegram_identity_cannot_link_two_pending_registrations(self):
        first_id = self.create_pending(username="first-pending")
        second_id = self.create_pending(username="second-pending")
        _, first_token = self.create_link(first_id)
        _, second_token = self.create_link(second_id)
        self.assertEqual(
            self.post_webhook(
                self.webhook_payload(first_token, update_id=1501, telegram_user_id=888),
                secret=self.WEBHOOK_SECRET,
            ).status_code,
            200,
        )
        conflict = self.post_webhook(
            self.webhook_payload(second_token, update_id=1502, telegram_user_id=888),
            secret=self.WEBHOOK_SECRET,
        )
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.get_json()["error"], "telegram_identity_already_linked")

    def test_concurrent_distinct_updates_can_only_consume_token_once(self):
        registration_id = self.create_pending()
        _, token = self.create_link(registration_id)

        def link(index):
            with self.app.test_client() as client:
                response = self.post_webhook(
                    self.webhook_payload(
                        token,
                        update_id=1600 + index,
                        telegram_user_id=900000 + index,
                        telegram_chat_id=900000 + index,
                    ),
                    secret=self.WEBHOOK_SECRET,
                    client=client,
                )
                return response.status_code

        with ThreadPoolExecutor(max_workers=6) as executor:
            statuses = list(executor.map(link, range(6)))
        self.assertEqual(statuses.count(200), 1)
        self.assertEqual(statuses.count(404), 5)
        with self.app.app_context(), open_database() as connection:
            linked = connection.execute("""
                SELECT telegram_user_id, telegram_chat_id, link_token_used_at
                FROM pending_registrations WHERE id = ?
            """, (registration_id,)).fetchone()
        self.assertIsNotNone(linked["telegram_user_id"])
        self.assertIsNotNone(linked["telegram_chat_id"])
        self.assertIsNotNone(linked["link_token_used_at"])

    def test_pending_registration_expiry_blocks_link_creation(self):
        registration_id = self.create_pending()
        with self.app.app_context(), open_database() as connection:
            connection.execute("""
                UPDATE pending_registrations SET created_at = ? WHERE id = ?
            """, ((utc_now() - timedelta(days=2)).isoformat(), registration_id))
        response, token = self.create_link(registration_id)
        self.assertEqual(response.status_code, 410)
        self.assertIsNone(token)
        with self.app.app_context(), open_database() as connection:
            status = connection.execute(
                "SELECT status FROM pending_registrations WHERE id = ?",
                (registration_id,),
            ).fetchone()[0]
        self.assertEqual(status, "expired")

    def test_email_compatibility_pending_cannot_be_linked_by_telegram_flow(self):
        registration_id = self.create_pending(username="legacy-email-pending")
        with self.app.app_context(), open_database() as connection:
            connection.execute("""
                UPDATE pending_registrations
                SET verification_channel = 'email', email = 'legacy@example.com'
                WHERE id = ?
            """, (registration_id,))
        link, token = self.create_link(registration_id)
        self.assertEqual(link.status_code, 404)
        self.assertIsNone(token)
        status = self.client.get(
            f"/api/auth/registration/{registration_id}/telegram-status"
        )
        self.assertEqual(status.status_code, 404)

    def test_telegram_link_creation_requires_csrf(self):
        csrf_database = Path(self.temporary_directory.name) / "telegram-csrf.db"
        csrf_app = self.create_test_app(
            csrf_database,
            WTF_CSRF_ENABLED=True,
            RATELIMIT_ENABLED=False,
        )
        client = csrf_app.test_client()
        csrf_token = client.get("/api/auth/csrf").get_json()["csrf_token"]
        registration_id = self.create_pending(client=client, csrf_token=csrf_token)
        missing = client.post(
            f"/api/auth/registration/{registration_id}/telegram-link", json={}
        )
        self.assertEqual(missing.status_code, 400)
        self.assertEqual(missing.get_json()["error"], "csrf_failed")
        accepted, token = self.create_link(
            registration_id,
            client=client,
            csrf_token=csrf_token,
        )
        self.assertEqual(accepted.status_code, 200)
        self.assertIsNotNone(token)


if __name__ == "__main__":
    unittest.main()
