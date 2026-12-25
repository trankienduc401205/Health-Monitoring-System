import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import local_health_monitor_runtime as runtime
import server


class PersistentLocalRuntimeTest(unittest.TestCase):
    DEVICE_ID = "esp32-persistent-test-01"
    DEVICE_KEY = "persistent-test-device-key-0123456789-ABCDEF"
    SHEET_ID = "persistent_test_sheet_id_0123456789ABCDE"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name).resolve()
        self.database = self.root / "health_monitor_local.db"

    def tearDown(self):
        self.temporary_directory.cleanup()

    def initialize(self):
        runtime.initialize_new_runtime_database(
            server,
            self.database,
            self.DEVICE_ID,
            self.DEVICE_KEY,
            self.SHEET_ID,
        )

    def test_new_database_is_marked_and_stores_only_device_key_hash(self):
        self.initialize()
        runtime.verify_runtime_database(
            self.database,
            self.DEVICE_ID,
            self.SHEET_ID,
        )
        with sqlite3.connect(self.database) as connection:
            marker = dict(connection.execute(
                "SELECT key, value FROM environment_metadata"
            ).fetchall())
            device = connection.execute(
                "SELECT api_key_hash, owner_user_id FROM devices WHERE device_id = ?",
                (self.DEVICE_ID,),
            ).fetchone()
        self.assertEqual(marker["environment"], runtime.RUNTIME_ENVIRONMENT)
        self.assertEqual(
            marker["google_sheet_id_sha256"],
            hashlib.sha256(self.SHEET_ID.encode("utf-8")).hexdigest(),
        )
        self.assertEqual(
            device[0],
            hashlib.sha256(self.DEVICE_KEY.encode("utf-8")).hexdigest(),
        )
        self.assertIsNone(device[1])

    def test_existing_database_rejects_a_different_google_sheet(self):
        self.initialize()
        with self.assertRaisesRegex(
            runtime.PersistentRuntimeError,
            "GOOGLE_SHEET_BINDING_MISMATCH",
        ):
            runtime.verify_runtime_database(
                self.database,
                self.DEVICE_ID,
                "different_sheet_id_0123456789ABCDEFGHI",
            )

    def test_database_path_must_be_outside_repository_and_not_protected(self):
        accepted, exists = runtime.validate_persistent_database_path(self.database)
        self.assertEqual(accepted, self.database)
        self.assertFalse(exists)
        with self.assertRaisesRegex(
            runtime.PersistentRuntimeError,
            "INSIDE_SOURCE_REPOSITORY",
        ):
            runtime.validate_persistent_database_path(
                runtime.PROJECT_ROOT / "new-local-runtime.db"
            )

        protected = self.root / "protected.db"
        protected.write_bytes(b"synthetic-protected-file")
        with patch.object(runtime, "PROTECTED_DATABASE_PATHS", (protected,)):
            with self.assertRaisesRegex(
                runtime.PersistentRuntimeError,
                "PROTECTED_DATABASE",
            ):
                runtime.validate_persistent_database_path(protected)

    def test_existing_database_preserves_rows_across_revalidation(self):
        self.initialize()
        with sqlite3.connect(self.database) as connection:
            connection.execute(
                """
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('PERSIST-001', 'Synthetic Persistent User', '2026-01-01T00:00:00+00:00')
                """
            )
        runtime.verify_runtime_database(
            self.database,
            self.DEVICE_ID,
            self.SHEET_ID,
        )
        with sqlite3.connect(self.database) as connection:
            count = connection.execute("SELECT COUNT(*) FROM patients").fetchone()[0]
        self.assertEqual(count, 1)

    def test_device_claim_is_explicit_and_idempotent(self):
        self.initialize()
        app = server.create_app({
            "TESTING": True,
            "DATABASE": self.database,
            "SECRET_KEY": "synthetic-session-secret",
            "OTP_HMAC_SECRET": "synthetic-otp-secret",
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
        })
        now = server.utc_now().isoformat()
        with app.app_context(), server.open_database() as connection:
            patient = connection.execute(
                """
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('PERSIST-002', 'Synthetic Owner', ?)
                """,
                (now,),
            )
            patient_id = patient.lastrowid
            user = connection.execute(
                """
                INSERT INTO users (
                    username, password_hash, role, is_active, created_at, patient_id
                ) VALUES ('persistent-user', 'synthetic-hash', 'patient', 1, ?, ?)
                """,
                (now, patient_id),
            )
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (user.lastrowid, patient_id),
            )

        self.assertEqual(
            runtime.claim_device_owner(
                server,
                app,
                self.DEVICE_ID,
                "persistent-user",
            ),
            "linked",
        )
        self.assertEqual(
            runtime.claim_device_owner(
                server,
                app,
                self.DEVICE_ID,
                "persistent-user",
            ),
            "already_linked",
        )

    def test_runtime_app_preserves_csrf_and_uses_trusted_ai(self):
        self.initialize()
        artifact = self.root / "health_monitor_trends_v2.joblib"
        artifact.write_bytes(b"synthetic-artifact-not-loaded")
        secrets_config = {
            "HEALTH_MONITOR_SECRET_KEY": "synthetic-session-secret",
            "HEALTH_MONITOR_OTP_SECRET": "synthetic-otp-secret",
            "TELEGRAM_WEBHOOK_SECRET": "synthetic-webhook-secret",
            "TELEGRAM_BOT_TOKEN": "synthetic-bot-token",
            "TELEGRAM_BOT_USERNAME": "synthetic_bot",
        }
        app = runtime.create_runtime_app(
            server,
            self.database,
            artifact,
            secrets_config,
        )
        self.assertNotEqual(app.config.get("WTF_CSRF_ENABLED"), False)
        self.assertEqual(app.config["AI_TRENDS_MODE"], "trusted_artifact")
        self.assertEqual(app.config["AI_TRENDS_ARTIFACT_PATH"], str(artifact))
        self.assertFalse(app.config["GOOGLE_SHEETS_SYNC_ENABLED"])


if __name__ == "__main__":
    unittest.main()
