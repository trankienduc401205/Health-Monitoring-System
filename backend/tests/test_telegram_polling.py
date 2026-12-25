import io
import json
import logging
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock, patch

from server import create_app, open_database, process_telegram_update
from telegram_polling import (
    MAX_RESPONSE_BYTES,
    TelegramPollingConflict,
    TelegramPollingProcessingError,
    TelegramPollingResponseError,
    TelegramPollingWorker,
    next_persisted_update_offset,
)


class MockResponse:
    def __init__(self, payload, status=200):
        self.payload = payload
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, _exception_type, _exception, _traceback):
        return False

    def read(self, limit=-1):
        return self.payload if limit < 0 else self.payload[:limit]


class FakeMutex:
    def __init__(self, _bot_username):
        self.entered = False

    def __enter__(self):
        self.entered = True
        return self

    def __exit__(self, _exception_type, _exception, _traceback):
        self.entered = False
        return False


class StopOnWaitEvent:
    def __init__(self):
        self.delays = []

    def is_set(self):
        return False

    def wait(self, delay):
        self.delays.append(delay)
        return True


class SequencedWaitEvent(StopOnWaitEvent):
    def wait(self, delay):
        self.delays.append(delay)
        return len(self.delays) >= 3


class TelegramPollingTest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "polling.db"
        self.sent_messages = []
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-only-polling-session-secret",
            "DATABASE": self.database,
            "WTF_CSRF_ENABLED": False,
            "RATELIMIT_ENABLED": False,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
            "REGISTRATION_VERIFICATION_CHANNEL": "telegram",
            "TELEGRAM_BOT_TOKEN": "synthetic-test-bot-token",
            "TELEGRAM_BOT_USERNAME": "HealthMonitorTestBot",
            "TELEGRAM_WEBHOOK_SECRET": "synthetic-webhook-secret",
            "TELEGRAM_MESSAGE_SENDER": (
                lambda chat_id, text: self.sent_messages.append((chat_id, text))
            ),
            "OTP_HMAC_SECRET": "synthetic-test-otp-secret",
        })

    def tearDown(self):
        self.temporary_directory.cleanup()

    def worker(self, **overrides):
        return TelegramPollingWorker(
            self.app,
            stop_event=overrides.pop("stop_event", threading.Event()),
            opener=overrides.pop("opener", Mock()),
            mutex_factory=overrides.pop("mutex_factory", FakeMutex),
            **overrides,
        )

    @staticmethod
    def encoded_response(result, **extra):
        payload = {"ok": True, "result": result}
        payload.update(extra)
        return json.dumps(payload).encode("utf-8")

    def test_create_app_and_module_import_do_not_start_polling(self):
        opener = Mock()
        worker = self.worker(opener=opener)
        self.assertEqual(next_persisted_update_offset(self.app), 0)
        opener.assert_not_called()
        self.assertFalse(worker.stop_event.is_set())

    def test_get_updates_request_is_bounded_and_contains_expected_offset(self):
        opener = Mock(return_value=MockResponse(self.encoded_response([])))
        worker = self.worker(opener=opener)
        self.assertEqual(worker._request_updates(37), [])
        request, = opener.call_args.args
        body = json.loads(request.data.decode("utf-8"))
        self.assertEqual(body["offset"], 37)
        self.assertEqual(body["allowed_updates"], ["message"])
        self.assertNotIn(worker.token, json.dumps(body))

    def test_updates_are_processed_sequentially_and_offset_advances(self):
        updates = [
            {"update_id": 10, "message": {"text": "Hello"}},
            {"update_id": 11, "callback_query": {"data": "ignored"}},
        ]
        worker = self.worker()
        with patch(
            "telegram_polling.process_telegram_update",
            side_effect=[({"status": "ignored_message"}, 200), ({"status": "ignored_update"}, 200)],
        ) as processor:
            offset = worker._process_batch(updates, 10)
        self.assertEqual(offset, 12)
        self.assertEqual(
            [call.args[0]["update_id"] for call in processor.call_args_list],
            [10, 11],
        )

    def test_ignored_update_is_persisted_for_restart_offset(self):
        update = {"update_id": 41, "callback_query": {"data": "ignored"}}
        with self.app.app_context():
            result, status = process_telegram_update(update)
        self.assertEqual(status, 200)
        self.assertEqual(result, {"status": "ignored_update"})
        self.assertEqual(next_persisted_update_offset(self.app), 42)

    def test_restart_resumes_after_largest_processed_update(self):
        with self.app.app_context(), open_database() as connection:
            connection.executemany(
                "INSERT INTO telegram_webhook_updates (update_id, received_at) VALUES (?, ?)",
                ((7, "2026-01-01T00:00:00+00:00"), (12, "2026-01-01T00:00:01+00:00")),
            )
        self.assertEqual(next_persisted_update_offset(self.app), 13)

    def test_replayed_update_is_idempotent(self):
        update = {"update_id": 51, "message": {"text": "Hello"}}
        with self.app.app_context():
            first = process_telegram_update(update)
            second = process_telegram_update(update)
        self.assertEqual(first, ({"status": "ignored_message"}, 200))
        self.assertEqual(second, ({"status": "duplicate_update"}, 200))
        with self.app.app_context(), open_database() as connection:
            count = connection.execute(
                "SELECT COUNT(*) FROM telegram_webhook_updates WHERE update_id = 51"
            ).fetchone()[0]
        self.assertEqual(count, 1)

    def test_invalid_json_ok_false_and_oversized_responses_are_rejected(self):
        responses = (
            b"not-json",
            b'{"ok":false,"result":[]}',
            b"x" * (MAX_RESPONSE_BYTES + 1),
        )
        for body in responses:
            with self.subTest(body_length=len(body)):
                worker = self.worker(opener=Mock(return_value=MockResponse(body)))
                with self.assertRaises(TelegramPollingResponseError):
                    worker._request_updates(0)

    def test_http_and_payload_409_are_fatal_conflicts(self):
        http_error = urllib.error.HTTPError(
            "https://redacted.invalid", 409, "conflict", {}, None
        )
        workers = (
            self.worker(opener=Mock(side_effect=http_error)),
            self.worker(opener=Mock(return_value=MockResponse(
                b'{"ok":false,"error_code":409}'
            ))),
        )
        for worker in workers:
            with self.subTest():
                with self.assertRaises(TelegramPollingConflict):
                    worker._request_updates(0)

    def test_pre_set_stop_event_makes_no_http_request(self):
        stop_event = threading.Event()
        stop_event.set()
        opener = Mock()
        final_offset = self.worker(
            stop_event=stop_event,
            opener=opener,
        ).run()
        self.assertEqual(final_offset, 0)
        opener.assert_not_called()

    def test_network_failure_uses_bounded_wait_and_stops_cleanly(self):
        stop_event = StopOnWaitEvent()
        opener = Mock(side_effect=urllib.error.URLError("synthetic outage"))
        final_offset = self.worker(
            stop_event=stop_event,
            opener=opener,
        ).run()
        self.assertEqual(final_offset, 0)
        self.assertEqual(stop_event.delays, [1])
        self.assertEqual(opener.call_count, 1)

    def test_network_error_log_does_not_expose_sensitive_values(self):
        stop_event = StopOnWaitEvent()
        sensitive = (
            self.app.config["TELEGRAM_BOT_TOKEN"],
            "123456",
            "987654321",
            "raw-update-text",
        )
        opener = Mock(side_effect=urllib.error.URLError(" ".join(sensitive)))
        output = io.StringIO()
        handler = logging.StreamHandler(output)
        self.app.logger.addHandler(handler)
        try:
            self.worker(stop_event=stop_event, opener=opener).run()
        finally:
            self.app.logger.removeHandler(handler)
            handler.close()
        captured = output.getvalue()
        self.assertIn("reason=network_error", captured)
        for value in sensitive:
            self.assertNotIn(value, captured)

    def test_backoff_doubles_and_resets_after_success(self):
        stop_event = SequencedWaitEvent()
        opener = Mock(side_effect=(
            urllib.error.URLError("first synthetic outage"),
            urllib.error.URLError("second synthetic outage"),
            MockResponse(self.encoded_response([])),
            urllib.error.URLError("third synthetic outage"),
        ))
        self.worker(stop_event=stop_event, opener=opener).run()
        self.assertEqual(stop_event.delays, [1, 2, 1])
        self.assertEqual(opener.call_count, 4)

    def test_mutex_conflict_prevents_http_consumption(self):
        class ConflictingMutex:
            def __init__(self, _bot_username):
                pass

            def __enter__(self):
                raise TelegramPollingConflict("polling_consumer_already_running")

            def __exit__(self, _exception_type, _exception, _traceback):
                return False

        opener = Mock()
        with self.assertRaises(TelegramPollingConflict):
            self.worker(opener=opener, mutex_factory=ConflictingMutex).run()
        opener.assert_not_called()

    def test_processing_failure_does_not_advance_later_updates(self):
        updates = [
            {"update_id": 70, "message": {"text": "Hello"}},
            {"update_id": 71, "message": {"text": "Hello again"}},
        ]
        worker = self.worker()
        with patch(
            "telegram_polling.process_telegram_update",
            side_effect=RuntimeError("synthetic database failure"),
        ) as processor:
            with self.assertRaisesRegex(
                TelegramPollingProcessingError,
                "local_update_processing_failed",
            ):
                worker._process_batch(updates, 70)
        self.assertEqual(processor.call_count, 1)


if __name__ == "__main__":
    unittest.main()

