import hashlib
import io
import os
import sqlite3
import tempfile
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from register_device import ProvisioningError, main, provision_staging_device
from server import initialize_database, utc_now
from staging_server import mark_new_staging_database


class StagingDeviceProvisioningTest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.database = self.root / "health_monitor_staging_test.db"
        self.production = self.root / "health_monitor.db"
        initialize_database(self.database)
        mark_new_staging_database(self.database)
        self.generated_api_keys = []

    def tearDown(self):
        self.temporary_directory.cleanup()

    def provision(self, device_id="esp32-staging-simulated", database=None):
        provision_staging_device(
            device_id,
            database or self.database,
            self.generated_api_keys.append,
            production_path=self.production,
        )

    def test_provisions_device_only_in_a_marked_staging_database(self):
        self.provision()

        self.assertEqual(len(self.generated_api_keys), 1)
        with closing(sqlite3.connect(self.database)) as connection:
            row = connection.execute(
                "SELECT device_id, is_active, owner_user_id FROM devices"
            ).fetchone()
        self.assertEqual(row, ("esp32-staging-simulated", 1, None))

    def test_missing_or_relative_database_path_is_rejected(self):
        for database in (None, "", "relative-staging.db"):
            with self.subTest(database=database):
                with self.assertRaises(ProvisioningError):
                    provision_staging_device(
                        "esp32-staging-simulated",
                        database,
                        self.generated_api_keys.append,
                        production_path=self.production,
                    )
        self.assertEqual(self.generated_api_keys, [])

        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit) as exit_context:
            main([
                "--device-id", "esp32-staging-simulated",
                "--api-key-output", str(self.root / "secret.txt"),
            ])
        self.assertEqual(exit_context.exception.code, 2)
        self.assertIn("--database", stderr.getvalue())

    def test_production_name_exact_path_and_alias_are_rejected(self):
        initialize_database(self.production)
        mark_new_staging_database(self.production)

        for database in (
                self.production,
                self.production.parent / "." / self.production.name,
        ):
            with self.subTest(database=database):
                with self.assertRaisesRegex(ProvisioningError, "production"):
                    provision_staging_device(
                        "esp32-staging-simulated",
                        database,
                        self.generated_api_keys.append,
                        production_path=self.production,
                    )

        alias = self.root / "production-hardlink-alias.db"
        try:
            os.link(self.production, alias)
        except OSError:
            alias = None
        if alias is not None:
            with self.assertRaisesRegex(ProvisioningError, "production"):
                provision_staging_device(
                    "esp32-staging-simulated",
                    alias,
                    self.generated_api_keys.append,
                    production_path=self.production,
                )
        self.assertEqual(self.generated_api_keys, [])

    def test_database_without_valid_staging_marker_is_rejected_without_writes(self):
        unmarked = self.root / "unmarked.db"
        initialize_database(unmarked)
        with self.assertRaisesRegex(ProvisioningError, "marker"):
            self.provision(database=unmarked)

        invalid_marker = self.root / "invalid-marker.db"
        initialize_database(invalid_marker)
        mark_new_staging_database(invalid_marker)
        with closing(sqlite3.connect(invalid_marker)) as connection:
            connection.execute(
                "UPDATE environment_metadata SET value = 'production' WHERE key = 'environment'"
            )
            connection.commit()
        with self.assertRaisesRegex(ProvisioningError, "environment=staging"):
            self.provision(database=invalid_marker)

        for database in (unmarked, invalid_marker):
            with closing(sqlite3.connect(database)) as connection:
                count = connection.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
            self.assertEqual(count, 0)
        self.assertEqual(self.generated_api_keys, [])

    def test_duplicate_device_id_is_rejected_without_disclosing_a_second_key(self):
        self.provision()
        first_key = self.generated_api_keys[0]

        with self.assertRaises(sqlite3.IntegrityError):
            self.provision()

        self.assertEqual(self.generated_api_keys, [first_key])
        with closing(sqlite3.connect(self.database)) as connection:
            count = connection.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
        self.assertEqual(count, 1)

    def test_api_key_is_stored_only_as_a_sha256_hash(self):
        self.provision()
        generated_key = self.generated_api_keys[0]

        with closing(sqlite3.connect(self.database)) as connection:
            stored_hash = connection.execute(
                "SELECT api_key_hash FROM devices WHERE device_id = ?",
                ("esp32-staging-simulated",),
            ).fetchone()[0]
            database_dump = "\n".join(connection.iterdump())
        self.assertEqual(stored_hash, hashlib.sha256(generated_key.encode()).hexdigest())
        self.assertNotEqual(stored_hash, generated_key)
        self.assertNotIn(generated_key, database_dump)

    def test_cli_delivers_api_key_only_through_an_exclusive_operator_file(self):
        secret_output = self.root / "operator-only-device-key.txt"
        stdout = io.StringIO()
        stderr = io.StringIO()

        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = main([
                "--database", str(self.database),
                "--device-id", "esp32-cli-staging-simulated",
                "--api-key-output", str(secret_output),
            ], production_path=self.production)

        generated_key = secret_output.read_text(encoding="utf-8").strip()
        self.assertEqual(exit_code, 0)
        self.assertTrue(generated_key)
        self.assertNotIn(generated_key, stdout.getvalue())
        self.assertNotIn(generated_key, stderr.getvalue())
        with closing(sqlite3.connect(self.database)) as connection:
            stored_hash = connection.execute(
                "SELECT api_key_hash FROM devices WHERE device_id = ?",
                ("esp32-cli-staging-simulated",),
            ).fetchone()[0]
        self.assertEqual(stored_hash, hashlib.sha256(generated_key.encode()).hexdigest())

        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            main([
                "--database", str(self.database),
                "--device-id", "another-device",
                "--api-key-output", str(secret_output),
            ], production_path=self.production)
        with closing(sqlite3.connect(self.database)) as connection:
            other_device_count = connection.execute(
                "SELECT COUNT(*) FROM devices WHERE device_id = 'another-device'"
            ).fetchone()[0]
        self.assertEqual(other_device_count, 0)

    def test_partial_os_write_retries_until_the_complete_key_is_persisted(self):
        secret_output = self.root / "partial-write-device-key.txt"
        real_write = os.write

        def short_write(file_descriptor, payload):
            return real_write(file_descriptor, bytes(payload[:3]))

        with mock.patch("register_device.os.write", side_effect=short_write) as write_mock:
            with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                exit_code = main([
                    "--database", str(self.database),
                    "--device-id", "esp32-partial-write",
                    "--api-key-output", str(secret_output),
                ], production_path=self.production)

        generated_key = secret_output.read_text(encoding="utf-8").strip()
        self.assertEqual(exit_code, 0)
        self.assertTrue(generated_key)
        self.assertGreater(write_mock.call_count, 1)
        with closing(sqlite3.connect(self.database)) as connection:
            stored_hash = connection.execute(
                "SELECT api_key_hash FROM devices WHERE device_id = ?",
                ("esp32-partial-write",),
            ).fetchone()[0]
        self.assertEqual(stored_hash, hashlib.sha256(generated_key.encode()).hexdigest())

    def test_file_write_failure_rolls_back_device_and_removes_partial_secret(self):
        secret_output = self.root / "failed-write-device-key.txt"
        real_write = os.write
        call_count = 0

        def fail_after_partial_write(file_descriptor, payload):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return real_write(file_descriptor, bytes(payload[:4]))
            raise OSError("simulated test-only write failure")

        with mock.patch(
                "register_device.os.write",
                side_effect=fail_after_partial_write,
        ):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main([
                    "--database", str(self.database),
                    "--device-id", "esp32-failed-write",
                    "--api-key-output", str(secret_output),
                ], production_path=self.production)

        self.assertEqual(call_count, 2)
        self.assertFalse(secret_output.exists())
        with closing(sqlite3.connect(self.database)) as connection:
            device_count = connection.execute(
                "SELECT COUNT(*) FROM devices WHERE device_id = ?",
                ("esp32-failed-write",),
            ).fetchone()[0]
        self.assertEqual(device_count, 0)

    def test_other_devices_sessions_and_measurement_history_are_unchanged(self):
        now = utc_now().isoformat()
        with closing(sqlite3.connect(self.database)) as connection:
            patient = connection.execute(
                "INSERT INTO patients (patient_code, full_name, created_at) VALUES (?, ?, ?)",
                ("STAGING-HISTORY", "Staging History", now),
            )
            connection.execute(
                """
                INSERT INTO devices (device_id, api_key_hash, is_active, created_at)
                VALUES (?, ?, 1, ?)
                """,
                ("existing-staging-device", hashlib.sha256(os.urandom(32)).hexdigest(), now),
            )
            session = connection.execute(
                """
                INSERT INTO measurement_sessions (
                    patient_id, device_id, started_at, status
                ) VALUES (?, ?, ?, 'active')
                """,
                (patient.lastrowid, "existing-staging-device", now),
            )
            connection.execute(
                """
                INSERT INTO measurements (
                    device_id, bpm, spo2, demo, received_at, patient_id, session_id
                ) VALUES (?, ?, ?, 1, ?, ?, ?)
                """,
                (
                    "existing-staging-device", 75.4, 98.3, now,
                    patient.lastrowid, session.lastrowid,
                ),
            )
            devices_before = connection.execute(
                "SELECT * FROM devices ORDER BY device_id"
            ).fetchall()
            sessions_before = connection.execute(
                "SELECT * FROM measurement_sessions ORDER BY id"
            ).fetchall()
            measurements_before = connection.execute(
                "SELECT * FROM measurements ORDER BY id"
            ).fetchall()
            connection.commit()

        self.provision()

        with closing(sqlite3.connect(self.database)) as connection:
            devices_after = connection.execute(
                "SELECT * FROM devices WHERE device_id != ? ORDER BY device_id",
                ("esp32-staging-simulated",),
            ).fetchall()
            sessions_after = connection.execute(
                "SELECT * FROM measurement_sessions ORDER BY id"
            ).fetchall()
            measurements_after = connection.execute(
                "SELECT * FROM measurements ORDER BY id"
            ).fetchall()
        self.assertEqual(devices_after, devices_before)
        self.assertEqual(sessions_after, sessions_before)
        self.assertEqual(measurements_after, measurements_before)


if __name__ == "__main__":
    unittest.main()
