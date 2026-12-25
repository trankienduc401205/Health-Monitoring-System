import hashlib
import inspect
import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path

import claim_staging_device
from claim_staging_device import ClaimError, claim_staging_device as claim_device, main


class StagingDeviceClaimTest(unittest.TestCase):
    DEVICE_ID = "esp32-staging-simulated-01"
    USERNAME = "dat"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.database = self.root / "health_monitor_staging_test.db"
        self.production = self.root / "health_monitor.db"
        self.api_key_hash = hashlib.sha256(os.urandom(32)).hexdigest()
        self.create_database(self.database)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def create_database(self, path, *, environment="staging", update_forbidden=False):
        connection = sqlite3.connect(path)
        try:
            connection.executescript(f"""
                PRAGMA foreign_keys = ON;
                CREATE TABLE environment_metadata (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE patients (
                    id INTEGER PRIMARY KEY,
                    patient_code TEXT NOT NULL UNIQUE,
                    full_name TEXT NOT NULL,
                    account_id INTEGER UNIQUE,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY,
                    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    role TEXT NOT NULL,
                    is_active INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    patient_id INTEGER UNIQUE REFERENCES patients(id)
                );
                CREATE TABLE devices (
                    device_id TEXT PRIMARY KEY,
                    api_key_hash TEXT NOT NULL,
                    is_active INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    owner_user_id INTEGER REFERENCES users(id)
                    {", CHECK(owner_user_id IS NULL)" if update_forbidden else ""}
                );
                CREATE UNIQUE INDEX devices_owner_user_id_unique
                    ON devices(owner_user_id) WHERE owner_user_id IS NOT NULL;
                CREATE TABLE measurement_sessions (
                    id INTEGER PRIMARY KEY,
                    patient_id INTEGER NOT NULL REFERENCES patients(id),
                    device_id TEXT NOT NULL,
                    started_at TEXT NOT NULL,
                    ended_at TEXT,
                    status TEXT NOT NULL
                );
                CREATE TABLE measurements (
                    id INTEGER PRIMARY KEY,
                    device_id TEXT NOT NULL,
                    bpm REAL NOT NULL,
                    spo2 REAL NOT NULL,
                    demo INTEGER NOT NULL,
                    received_at TEXT NOT NULL,
                    patient_id INTEGER REFERENCES patients(id),
                    session_id INTEGER REFERENCES measurement_sessions(id)
                );
            """)
            connection.execute(
                "INSERT INTO environment_metadata (key, value) VALUES ('environment', ?)",
                (environment,),
            )
            connection.execute(
                "INSERT INTO patients VALUES (1, 'STAGING-P001', 'Staging User', 1, 'now')"
            )
            connection.execute(
                "INSERT INTO users VALUES (1, ?, 'not-a-real-password', 'patient', 1, 'now', 1)",
                (self.USERNAME,),
            )
            connection.execute(
                "INSERT INTO devices VALUES (?, ?, 1, 'now', NULL)",
                (self.DEVICE_ID, self.api_key_hash),
            )
            connection.commit()
        finally:
            connection.close()

    def claim(self, **kwargs):
        claim_device(
            kwargs.get("database", self.database),
            kwargs.get("device_id", self.DEVICE_ID),
            kwargs.get("username", self.USERNAME),
            production_path=kwargs.get("production_path", self.production),
        )

    def owner(self, device_id=None):
        with closing(sqlite3.connect(self.database)) as connection:
            row = connection.execute(
                "SELECT owner_user_id FROM devices WHERE device_id = ?",
                (device_id or self.DEVICE_ID,),
            ).fetchone()
        return row[0] if row else None

    def test_claims_exactly_one_device_without_other_changes(self):
        with closing(sqlite3.connect(self.database)) as connection:
            schema_before = claim_staging_device.schema_fingerprint(connection)
            hash_before = connection.execute(
                "SELECT api_key_hash FROM devices WHERE device_id = ?", (self.DEVICE_ID,)
            ).fetchone()[0]
            measurements_before = connection.execute("SELECT * FROM measurements").fetchall()

        self.claim()

        with closing(sqlite3.connect(self.database)) as connection:
            device = connection.execute(
                "SELECT owner_user_id, is_active, api_key_hash FROM devices WHERE device_id = ?",
                (self.DEVICE_ID,),
            ).fetchone()
            schema_after = claim_staging_device.schema_fingerprint(connection)
            measurements_after = connection.execute("SELECT * FROM measurements").fetchall()
        self.assertEqual(device[0], 1)
        self.assertEqual(device[1], 1)
        self.assertEqual(device[2], hash_before)
        self.assertEqual(schema_after, schema_before)
        self.assertEqual(measurements_after, measurements_before)

    def test_missing_device_is_rejected(self):
        with self.assertRaisesRegex(ClaimError, "device must exist"):
            self.claim(device_id="missing-device")

    def test_missing_or_inactive_user_is_rejected(self):
        with self.assertRaisesRegex(ClaimError, "user must exist"):
            self.claim(username="missing-user")
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE users SET is_active = 0 WHERE id = 1")
            connection.commit()
        with self.assertRaisesRegex(ClaimError, "identity or status"):
            self.claim()
        self.assertIsNone(self.owner())

    def test_invalid_patient_link_is_rejected(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE patients SET account_id = NULL WHERE id = 1")
            connection.commit()
        with self.assertRaisesRegex(ClaimError, "patient link"):
            self.claim()
        self.assertIsNone(self.owner())

    def test_inactive_device_is_rejected(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE devices SET is_active = 0")
            connection.commit()
        with self.assertRaisesRegex(ClaimError, "device is inactive"):
            self.claim()
        self.assertIsNone(self.owner())

    def test_device_with_owner_is_rejected(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("UPDATE devices SET owner_user_id = 1")
            connection.commit()
        with self.assertRaisesRegex(ClaimError, "already has an owner"):
            self.claim()

    def test_user_with_another_device_is_rejected(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "INSERT INTO devices VALUES ('other-device', ?, 1, 'now', 1)",
                (hashlib.sha256(os.urandom(32)).hexdigest(),),
            )
            connection.commit()
        with self.assertRaisesRegex(ClaimError, "already owns a device"):
            self.claim()
        self.assertIsNone(self.owner())

    def test_conflicting_session_is_rejected(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "INSERT INTO patients VALUES (2, 'STAGING-P002', 'Other', NULL, 'now')"
            )
            connection.execute(
                "INSERT INTO measurement_sessions VALUES (1, 2, ?, 'now', NULL, 'active')",
                (self.DEVICE_ID,),
            )
            connection.commit()
        with self.assertRaisesRegex(ClaimError, "conflicting active session"):
            self.claim()
        self.assertIsNone(self.owner())

    def test_non_staging_environment_is_rejected(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute(
                "UPDATE environment_metadata SET value = 'production' WHERE key = 'environment'"
            )
            connection.commit()
        with self.assertRaisesRegex(ClaimError, "environment=staging"):
            self.claim()
        self.assertIsNone(self.owner())

    def test_missing_or_relative_database_is_rejected(self):
        with self.assertRaisesRegex(ClaimError, "already exist"):
            self.claim(database=self.root / "missing.db")
        with self.assertRaisesRegex(ClaimError, "absolute"):
            self.claim(database="relative.db")

    def test_production_path_and_hardlink_alias_are_rejected(self):
        self.create_database(self.production)
        with self.assertRaisesRegex(ClaimError, "production"):
            self.claim(database=self.production, production_path=self.production)
        alias = self.root / "production-alias.db"
        try:
            os.link(self.production, alias)
        except OSError:
            alias = None
        if alias is not None:
            with self.assertRaisesRegex(ClaimError, "production"):
                self.claim(database=alias, production_path=self.production)

    def test_failed_update_rolls_back(self):
        forbidden = self.root / "update-forbidden.db"
        self.create_database(forbidden, update_forbidden=True)
        with self.assertRaises(sqlite3.IntegrityError):
            self.claim(database=forbidden)
        with closing(sqlite3.connect(forbidden)) as connection:
            owner = connection.execute(
                "SELECT owner_user_id FROM devices WHERE device_id = ?", (self.DEVICE_ID,)
            ).fetchone()[0]
        self.assertIsNone(owner)

    def test_devices_update_trigger_is_rejected_without_firing(self):
        with closing(sqlite3.connect(self.database)) as connection:
            connection.execute("CREATE TABLE trigger_audit (value TEXT)")
            connection.execute("""
                CREATE TRIGGER device_update_audit AFTER UPDATE ON devices
                BEGIN INSERT INTO trigger_audit VALUES ('fired'); END
            """)
            connection.commit()
        with self.assertRaisesRegex(ClaimError, "UPDATE triggers"):
            self.claim()
        with closing(sqlite3.connect(self.database)) as connection:
            audit_count = connection.execute("SELECT COUNT(*) FROM trigger_audit").fetchone()[0]
        self.assertEqual(audit_count, 0)
        self.assertIsNone(self.owner())

    def test_tool_has_no_flask_or_migration_dependencies_and_prints_no_secret(self):
        source = inspect.getsource(claim_staging_device)
        self.assertNotIn("import server", source)
        self.assertNotIn("import staging_server", source)
        self.assertNotIn("initialize_database", source)
        for forbidden_sql in ("CREATE TABLE", "ALTER TABLE", "DROP TABLE", "INSERT INTO", "DELETE FROM"):
            self.assertNotIn(forbidden_sql, source)

        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = main([
                "--database", str(self.database),
                "--device-id", self.DEVICE_ID,
                "--username", self.USERNAME,
            ], production_path=self.production)
        output = stdout.getvalue() + stderr.getvalue()
        self.assertEqual(exit_code, 0)
        self.assertNotIn(self.api_key_hash, output)


if __name__ == "__main__":
    unittest.main()
