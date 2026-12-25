import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from database_snapshot import backup_database, capture_snapshot
from migrate_user_architecture_dry_run import (
    apply_migration_to_copy,
    run_dry_run,
    validate_migration,
)
from server import initialize_database, open_database, utc_now


class UserArchitectureMigrationTest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.source = self.root / "source.db"
        initialize_database(self.source)
        now = utc_now().isoformat()
        with open_database(self.source) as connection:
            patient = connection.execute(
                "INSERT INTO patients (patient_code, full_name, created_at) VALUES (?, ?, ?)",
                ("P001", "Existing Patient", now),
            )
            patient_id = patient.lastrowid
            user = connection.execute("""
                INSERT INTO users (username, password_hash, role, is_active, created_at, patient_id)
                VALUES ('existing-user', 'hash', 'patient', 1, ?, ?)
            """, (now, patient_id))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (user.lastrowid, patient_id),
            )
            connection.execute("""
                INSERT INTO users (username, password_hash, role, is_active, created_at, patient_id)
                VALUES ('legacy-admin', 'hash', 'admin', 1, ?, NULL)
            """, (now,))
            connection.execute("""
                INSERT INTO devices (device_id, api_key_hash, is_active, created_at)
                VALUES ('esp32-test', ?, 1, ?)
            """, (hashlib.sha256(b"device-key").hexdigest(), now))
            session = connection.execute("""
                INSERT INTO measurement_sessions (patient_id, device_id, started_at, status)
                VALUES (?, 'esp32-test', ?, 'active')
            """, (patient_id, now))
            measurement = connection.execute("""
                INSERT INTO measurements
                    (device_id, bpm, spo2, demo, received_at, patient_id, session_id)
                VALUES ('esp32-test', 72, 98, 0, ?, ?, ?)
            """, (now, patient_id, session.lastrowid))
            connection.execute("""
                INSERT INTO google_sheets_outbox
                    (measurement_id, status, attempt_count, next_attempt_at, created_at)
                VALUES (?, 'pending', 0, ?, ?)
            """, (measurement.lastrowid, now, now))

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_backup_api_includes_committed_wal_content(self):
        writer = sqlite3.connect(self.source)
        try:
            writer.execute("PRAGMA journal_mode = WAL")
            writer.execute("CREATE TABLE wal_probe (id INTEGER PRIMARY KEY, value TEXT)")
            writer.execute("INSERT INTO wal_probe (value) VALUES ('latest')")
            writer.commit()
            backup = self.root / "wal-backup.db"
            backup_database(self.source, backup)
            copied = sqlite3.connect(backup)
            try:
                self.assertEqual(
                    copied.execute("SELECT value FROM wal_probe").fetchone()[0], "latest"
                )
            finally:
                copied.close()
        finally:
            writer.close()

    def test_backup_refuses_to_overwrite_or_target_source(self):
        with self.assertRaises(ValueError):
            backup_database(self.source, self.source)
        existing = self.root / "existing.db"
        existing.write_bytes(b"do-not-overwrite")
        with self.assertRaises(FileExistsError):
            backup_database(self.source, existing)
        self.assertEqual(existing.read_bytes(), b"do-not-overwrite")

    def test_migration_changes_only_approved_rows_and_schema(self):
        working = self.root / "working.db"
        backup_database(self.source, working)
        before = capture_snapshot(working)
        converted = apply_migration_to_copy(working)
        after = capture_snapshot(working)
        validation = validate_migration(before, after, converted)

        self.assertTrue(validation["validation_ok"], validation)
        self.assertEqual(len(converted), 1)
        self.assertTrue(all(
            result["unchanged"]
            for result in validation["exactly_preserved_tables"].values()
        ))
        self.assertTrue(validation["patients"]["existing_rows_unchanged"])
        self.assertTrue(validation["patients"]["approved_delta_valid"])
        self.assertTrue(validation["users"]["approved_delta_valid"])

        connection = sqlite3.connect(working)
        try:
            migrated = connection.execute("""
                SELECT role, patient_id FROM users WHERE username = 'legacy-admin'
            """).fetchone()
            profile = connection.execute("""
                SELECT patient_code, account_id FROM patients WHERE id = ?
            """, (migrated[1],)).fetchone()
            channel_default = next(
                row[4]
                for row in connection.execute(
                    "PRAGMA table_info(pending_registrations)"
                )
                if row[1] == "verification_channel"
            )
        finally:
            connection.close()
        self.assertEqual(migrated[0], "patient")
        self.assertEqual(profile[0], "LEGACY-U2")
        self.assertEqual(profile[1], 2)
        self.assertEqual(channel_default, "'telegram'")

    def test_full_dry_run_keeps_source_and_pristine_backup_unmigrated(self):
        source_before = capture_snapshot(self.source)
        backup = self.root / "pristine.db"
        report_path = self.root / "report.json"
        report = run_dry_run(self.source, backup, report_path)
        source_after = capture_snapshot(self.source)

        self.assertTrue(report["validation"]["validation_ok"])
        self.assertTrue(report["validation"]["pristine_backup_unchanged"])
        self.assertTrue(report_path.is_file())
        self.assertEqual(
            source_before["tables"]["measurements"]["data_sha256"],
            source_after["tables"]["measurements"]["data_sha256"],
        )
        pristine = sqlite3.connect(backup)
        try:
            self.assertEqual(
                pristine.execute("SELECT COUNT(*) FROM pending_registrations").fetchone()[0],
                0,
            )
            self.assertEqual(
                pristine.execute("SELECT COUNT(*) FROM telegram_accounts").fetchone()[0],
                0,
            )
            self.assertIsNone(pristine.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone())
        finally:
            pristine.close()


if __name__ == "__main__":
    unittest.main()
