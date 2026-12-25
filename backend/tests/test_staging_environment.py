import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from server import DB_PATH
from staging_server import (
    create_staging_app,
    staging_database_path,
    telegram_configuration_errors,
    validate_staging_database,
)


class StagingEnvironmentTest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.database = self.root / "health_monitor_staging.db"
        self.environ = {
            "HEALTH_MONITOR_STAGING_DATABASE": str(self.database),
            "HEALTH_MONITOR_SECRET_KEY": "f" * 40,
            "HEALTH_MONITOR_OTP_SECRET": "o" * 40,
            "TELEGRAM_BOT_TOKEN": "test-token-not-used-on-network",
            "TELEGRAM_BOT_USERNAME": "HealthMonitorStageBot",
            "TELEGRAM_WEBHOOK_SECRET": "w" * 40,
            "HEALTH_MONITOR_SMTP_HOST": "smtp.example.test",
            "HEALTH_MONITOR_SMTP_PORT": "587",
            "HEALTH_MONITOR_SMTP_USERNAME": "staging@example.test",
            "HEALTH_MONITOR_SMTP_PASSWORD": "test-password-not-used-on-network",
            "HEALTH_MONITOR_SMTP_FROM": "staging@example.test",
            "SESSION_COOKIE_SECURE": "0",
        }

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_new_staging_database_is_explicit_marked_empty_and_valid(self):
        app = create_staging_app(
            self.environ,
            require_telegram=True,
            test_config={
                "TESTING": True,
                "WTF_CSRF_ENABLED": False,
                "RATELIMIT_ENABLED": False,
                "TELEGRAM_MESSAGE_SENDER": lambda _chat_id, _text: None,
            },
        )
        report = app.config["STAGING_PREFLIGHT"]
        self.assertEqual(Path(app.config["DATABASE"]), self.database.resolve())
        self.assertFalse(app.config["GOOGLE_SHEETS_SYNC_ENABLED"])
        self.assertEqual(app.config["REGISTRATION_VERIFICATION_CHANNEL"], "telegram")
        self.assertEqual(report["environment"], "staging")
        self.assertEqual(report["integrity_check"], "ok")
        self.assertEqual(report["foreign_key_violations"], 0)
        self.assertTrue(report["required_tables_present"])
        self.assertTrue(report["required_pending_columns_present"])
        self.assertTrue(report["required_indexes_present"])
        self.assertEqual(report["device_count"], 0)

    def test_existing_marked_staging_database_can_restart(self):
        first = create_staging_app(
            self.environ,
            test_config={"TESTING": True, "RATELIMIT_ENABLED": False},
        )
        second = create_staging_app(
            self.environ,
            test_config={"TESTING": True, "RATELIMIT_ENABLED": False},
        )
        self.assertEqual(first.config["DATABASE"], second.config["DATABASE"])
        self.assertEqual(validate_staging_database(self.database)["environment"], "staging")

    def test_unmarked_existing_database_is_rejected_without_changes(self):
        connection = sqlite3.connect(self.database)
        try:
            connection.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
            connection.commit()
        finally:
            connection.close()
        hash_before = hashlib.sha256(self.database.read_bytes()).hexdigest()
        with self.assertRaisesRegex(RuntimeError, "not marked as staging"):
            create_staging_app(self.environ)
        self.assertEqual(hashlib.sha256(self.database.read_bytes()).hexdigest(), hash_before)

    def test_production_path_and_filename_are_rejected(self):
        production_environment = dict(self.environ)
        production_environment["HEALTH_MONITOR_STAGING_DATABASE"] = str(DB_PATH.resolve())
        with self.assertRaisesRegex(RuntimeError, "production database"):
            staging_database_path(production_environment)

        copied_name_environment = dict(self.environ)
        copied_name_environment["HEALTH_MONITOR_STAGING_DATABASE"] = str(
            self.root / "health_monitor.db"
        )
        with self.assertRaisesRegex(RuntimeError, "production database"):
            staging_database_path(copied_name_environment)

    def test_relative_or_missing_database_path_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "Set HEALTH_MONITOR_STAGING_DATABASE"):
            staging_database_path({})
        relative = dict(self.environ)
        relative["HEALTH_MONITOR_STAGING_DATABASE"] = "staging.db"
        with self.assertRaisesRegex(RuntimeError, "absolute path"):
            staging_database_path(relative)

    def test_real_run_requires_telegram_settings_and_distinct_nontrivial_secrets(self):
        missing = dict(self.environ)
        missing.pop("TELEGRAM_BOT_TOKEN")
        self.assertIn(
            "Missing TELEGRAM_BOT_TOKEN",
            telegram_configuration_errors(missing),
        )

        reused = dict(self.environ)
        reused["HEALTH_MONITOR_OTP_SECRET"] = reused["HEALTH_MONITOR_SECRET_KEY"]
        self.assertIn(
            "Flask, OTP and webhook secrets must be different",
            telegram_configuration_errors(reused),
        )

        short = dict(self.environ)
        short["TELEGRAM_WEBHOOK_SECRET"] = "short"
        self.assertIn(
            "TELEGRAM_WEBHOOK_SECRET must contain at least 32 characters",
            telegram_configuration_errors(short),
        )

    def test_google_production_environment_is_ignored(self):
        environment = dict(self.environ)
        environment["GOOGLE_APPLICATION_CREDENTIALS"] = "production-credentials.json"
        environment["GOOGLE_SHEET_ID"] = "production-sheet-id"
        app = create_staging_app(
            environment,
            test_config={"TESTING": True, "RATELIMIT_ENABLED": False},
        )
        self.assertFalse(app.config["GOOGLE_SHEETS_SYNC_ENABLED"])


if __name__ == "__main__":
    unittest.main()
