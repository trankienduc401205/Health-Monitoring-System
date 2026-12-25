import hashlib
import shutil
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from werkzeug.security import generate_password_hash

from server import create_app, initialize_database, open_database, utc_now


class DeviceOwnershipTest(unittest.TestCase):
    OWNED_DEVICE_ID = "esp32-owned-test"
    OWNED_DEVICE_KEY = "test-only-owned-key"
    UNOWNED_DEVICE_ID = "esp32-unowned-test"
    UNOWNED_DEVICE_KEY = "test-only-unowned-key"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "ownership-test.db"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-only-ownership-secret",
            "DATABASE": self.database,
            "WTF_CSRF_ENABLED": False,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
        })
        self.client = self.app.test_client()
        now = utc_now().isoformat()

        with self.app.app_context(), open_database() as connection:
            patient_one = connection.execute(
                "INSERT INTO patients (patient_code, full_name, created_at) VALUES (?, ?, ?)",
                ("OWNER-P001", "Owner One", now),
            )
            self.patient_one_id = patient_one.lastrowid
            patient_two = connection.execute(
                "INSERT INTO patients (patient_code, full_name, created_at) VALUES (?, ?, ?)",
                ("OWNER-P002", "Owner Two", now),
            )
            self.patient_two_id = patient_two.lastrowid

            user_one = connection.execute(
                """
                INSERT INTO users (
                    username, password_hash, role, is_active, created_at, patient_id
                ) VALUES (?, ?, 'patient', 1, ?, ?)
                """,
                (
                    "owner-one",
                    generate_password_hash("test-owner-one-password", method="scrypt"),
                    now,
                    self.patient_one_id,
                ),
            )
            self.user_one_id = user_one.lastrowid
            user_two = connection.execute(
                """
                INSERT INTO users (
                    username, password_hash, role, is_active, created_at, patient_id
                ) VALUES (?, ?, 'patient', 1, ?, ?)
                """,
                (
                    "owner-two",
                    generate_password_hash("test-owner-two-password", method="scrypt"),
                    now,
                    self.patient_two_id,
                ),
            )
            self.user_two_id = user_two.lastrowid
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (self.user_one_id, self.patient_one_id),
            )
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (self.user_two_id, self.patient_two_id),
            )

            connection.execute(
                """
                INSERT INTO devices (
                    device_id, api_key_hash, is_active, created_at, owner_user_id
                ) VALUES (?, ?, 1, ?, ?)
                """,
                (
                    self.OWNED_DEVICE_ID,
                    hashlib.sha256(self.OWNED_DEVICE_KEY.encode()).hexdigest(),
                    now,
                    self.user_one_id,
                ),
            )
            connection.execute(
                """
                INSERT INTO devices (device_id, api_key_hash, is_active, created_at)
                VALUES (?, ?, 1, ?)
                """,
                (
                    self.UNOWNED_DEVICE_ID,
                    hashlib.sha256(self.UNOWNED_DEVICE_KEY.encode()).hexdigest(),
                    now,
                ),
            )

    def tearDown(self):
        self.temporary_directory.cleanup()

    def device_headers(self, key=None):
        return {"Authorization": f"Bearer {key or self.OWNED_DEVICE_KEY}"}

    def get_owned_session(self, client=None):
        active_client = client or self.client
        return active_client.get(
            f"/api/device/measurement-session?device_id={self.OWNED_DEVICE_ID}",
            headers=self.device_headers(),
        )

    def test_one_account_can_own_at_most_one_device(self):
        with self.assertRaises(sqlite3.IntegrityError):
            with self.app.app_context(), open_database() as connection:
                connection.execute(
                    """
                    INSERT INTO devices (
                        device_id, api_key_hash, is_active, created_at, owner_user_id
                    ) VALUES (?, ?, 1, ?, ?)
                    """,
                    (
                        "second-device-for-owner-one",
                        hashlib.sha256(b"another-test-key").hexdigest(),
                        utc_now().isoformat(),
                        self.user_one_id,
                    ),
                )

    def test_unowned_device_does_not_claim_an_owner_or_create_a_session(self):
        response = self.client.get(
            f"/api/device/measurement-session?device_id={self.UNOWNED_DEVICE_ID}",
            headers=self.device_headers(self.UNOWNED_DEVICE_KEY),
        )
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["error"], "no_active_measurement_session")

        with self.app.app_context(), open_database() as connection:
            device = connection.execute(
                "SELECT owner_user_id FROM devices WHERE device_id = ?",
                (self.UNOWNED_DEVICE_ID,),
            ).fetchone()
            session_count = connection.execute(
                "SELECT COUNT(*) FROM measurement_sessions WHERE device_id = ?",
                (self.UNOWNED_DEVICE_ID,),
            ).fetchone()[0]
        self.assertIsNone(device["owner_user_id"])
        self.assertEqual(session_count, 0)

    def test_owned_device_still_requires_correct_bearer_key(self):
        path = f"/api/device/measurement-session?device_id={self.OWNED_DEVICE_ID}"
        self.assertEqual(self.client.get(path).status_code, 401)
        self.assertEqual(
            self.client.get(
                path,
                headers={"Authorization": "Bearer wrong-test-key"},
            ).status_code,
            403,
        )

    def test_owned_device_gets_an_automatic_session_without_admin(self):
        response = self.get_owned_session()
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["device_id"], self.OWNED_DEVICE_ID)
        self.assertEqual(body["status"], "active")

        with self.app.app_context(), open_database() as connection:
            session = connection.execute(
                "SELECT patient_id, status FROM measurement_sessions WHERE id = ?",
                (body["session_id"],),
            ).fetchone()
        self.assertEqual(session["patient_id"], self.patient_one_id)
        self.assertEqual(session["status"], "active")

    def test_concurrent_polling_creates_only_one_active_session(self):
        def poll_session(_):
            with self.app.test_client() as client:
                response = self.get_owned_session(client)
                return response.status_code, response.get_json()

        with ThreadPoolExecutor(max_workers=6) as executor:
            results = list(executor.map(poll_session, range(12)))

        self.assertTrue(all(status == 200 for status, _ in results))
        self.assertEqual(len({body["session_id"] for _, body in results}), 1)
        with self.app.app_context(), open_database() as connection:
            active_count = connection.execute(
                """
                SELECT COUNT(*) FROM measurement_sessions
                WHERE device_id = ? AND status = 'active'
                """,
                (self.OWNED_DEVICE_ID,),
            ).fetchone()[0]
        self.assertEqual(active_count, 1)

    def test_owned_device_posts_current_firmware_json_to_the_owner(self):
        session_response = self.get_owned_session()
        self.assertEqual(session_response.status_code, 200)
        session_id = session_response.get_json()["session_id"]

        response = self.client.post(
            "/api/measurements",
            headers=self.device_headers(),
            json={
                "device_id": self.OWNED_DEVICE_ID,
                "bpm": 73.2,
                "spo2": 98.4,
                "demo": False,
                "session_id": session_id,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_json()["status"], "received")

        with self.app.app_context(), open_database() as connection:
            measurement = connection.execute(
                """
                SELECT bpm, spo2, patient_id, session_id
                FROM measurements ORDER BY id DESC LIMIT 1
                """
            ).fetchone()
        self.assertAlmostEqual(measurement["bpm"], 73.2)
        self.assertAlmostEqual(measurement["spo2"], 98.4)
        self.assertEqual(measurement["patient_id"], self.patient_one_id)
        self.assertEqual(measurement["session_id"], session_id)

    def test_other_account_cannot_see_owned_device_measurements(self):
        session_id = self.get_owned_session().get_json()["session_id"]
        self.client.post(
            "/api/measurements",
            headers=self.device_headers(),
            json={
                "device_id": self.OWNED_DEVICE_ID,
                "bpm": 74,
                "spo2": 99,
                "demo": False,
                "session_id": session_id,
            },
        )

        login = self.client.post(
            "/api/auth/login",
            json={"username": "owner-two", "password": "test-owner-two-password"},
        )
        self.assertEqual(login.status_code, 200)
        history = self.client.get("/api/measurements?limit=100")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history.get_json(), [])

    def test_unowned_device_keeps_legacy_admin_session_contract(self):
        now = utc_now().isoformat()
        with self.app.app_context(), open_database() as connection:
            session = connection.execute(
                """
                INSERT INTO measurement_sessions (
                    patient_id, device_id, started_at, status
                ) VALUES (?, ?, ?, 'active')
                """,
                (self.patient_two_id, self.UNOWNED_DEVICE_ID, now),
            )
            session_id = session.lastrowid

        session_response = self.client.get(
            f"/api/device/measurement-session?device_id={self.UNOWNED_DEVICE_ID}",
            headers=self.device_headers(self.UNOWNED_DEVICE_KEY),
        )
        self.assertEqual(session_response.status_code, 200)
        self.assertEqual(session_response.get_json()["session_id"], session_id)

        post_response = self.client.post(
            "/api/measurements",
            headers=self.device_headers(self.UNOWNED_DEVICE_KEY),
            json={
                "device_id": self.UNOWNED_DEVICE_ID,
                "bpm": 80,
                "spo2": 97,
                "demo": True,
                "session_id": session_id,
            },
        )
        self.assertEqual(post_response.status_code, 200)


class DeviceOwnershipCliTest(unittest.TestCase):
    CLAIMABLE_DEVICE_ID = "esp32-cli-claimable"
    CLAIMABLE_DEVICE_KEY = "test-only-cli-claimable-key"
    OWNED_DEVICE_ID = "esp32-cli-owned"
    OWNED_DEVICE_KEY = "test-only-cli-owned-key"
    CONFLICT_DEVICE_ID = "esp32-cli-conflict"
    CONFLICT_DEVICE_KEY = "test-only-cli-conflict-key"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "ownership-cli-test.db"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-only-ownership-cli-secret",
            "DATABASE": self.database,
            "WTF_CSRF_ENABLED": False,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
        })
        self.client = self.app.test_client()
        self.runner = self.app.test_cli_runner()
        now = utc_now().isoformat()

        with self.app.app_context(), open_database() as connection:
            first_patient = connection.execute(
                "INSERT INTO patients (patient_code, full_name, created_at) VALUES (?, ?, ?)",
                ("CLI-P001", "CLI Owner One", now),
            )
            self.first_patient_id = first_patient.lastrowid
            second_patient = connection.execute(
                "INSERT INTO patients (patient_code, full_name, created_at) VALUES (?, ?, ?)",
                ("CLI-P002", "CLI Owner Two", now),
            )
            self.second_patient_id = second_patient.lastrowid
            inactive_patient = connection.execute(
                "INSERT INTO patients (patient_code, full_name, created_at) VALUES (?, ?, ?)",
                ("CLI-P003", "CLI Inactive Owner", now),
            )
            self.inactive_patient_id = inactive_patient.lastrowid

            first_user = connection.execute(
                """
                INSERT INTO users (
                    username, password_hash, role, is_active, created_at, patient_id
                ) VALUES (?, ?, 'patient', 1, ?, ?)
                """,
                (
                    "cli-owner-one",
                    generate_password_hash("test-cli-owner-one-password", method="scrypt"),
                    now,
                    self.first_patient_id,
                ),
            )
            self.first_user_id = first_user.lastrowid
            second_user = connection.execute(
                """
                INSERT INTO users (
                    username, password_hash, role, is_active, created_at, patient_id
                ) VALUES (?, ?, 'patient', 1, ?, ?)
                """,
                (
                    "cli-owner-two",
                    generate_password_hash("test-cli-owner-two-password", method="scrypt"),
                    now,
                    self.second_patient_id,
                ),
            )
            self.second_user_id = second_user.lastrowid
            inactive_user = connection.execute(
                """
                INSERT INTO users (
                    username, password_hash, role, is_active, created_at, patient_id
                ) VALUES (?, ?, 'patient', 0, ?, ?)
                """,
                (
                    "cli-inactive-owner",
                    generate_password_hash("test-cli-inactive-password", method="scrypt"),
                    now,
                    self.inactive_patient_id,
                ),
            )
            self.inactive_user_id = inactive_user.lastrowid
            no_patient_user = connection.execute(
                """
                INSERT INTO users (
                    username, password_hash, role, is_active, created_at, patient_id
                ) VALUES (?, ?, 'admin', 1, ?, NULL)
                """,
                (
                    "cli-no-patient",
                    generate_password_hash("test-cli-no-patient-password", method="scrypt"),
                    now,
                ),
            )
            self.no_patient_user_id = no_patient_user.lastrowid

            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (self.first_user_id, self.first_patient_id),
            )
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (self.second_user_id, self.second_patient_id),
            )
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (self.inactive_user_id, self.inactive_patient_id),
            )

            for device_id, key, owner_user_id in (
                (self.CLAIMABLE_DEVICE_ID, self.CLAIMABLE_DEVICE_KEY, None),
                (self.OWNED_DEVICE_ID, self.OWNED_DEVICE_KEY, self.first_user_id),
                (self.CONFLICT_DEVICE_ID, self.CONFLICT_DEVICE_KEY, None),
            ):
                connection.execute(
                    """
                    INSERT INTO devices (
                        device_id, api_key_hash, is_active, created_at, owner_user_id
                    ) VALUES (?, ?, 1, ?, ?)
                    """,
                    (
                        device_id,
                        hashlib.sha256(key.encode()).hexdigest(),
                        now,
                        owner_user_id,
                    ),
                )

            conflict_session = connection.execute(
                """
                INSERT INTO measurement_sessions (
                    patient_id, device_id, started_at, status
                ) VALUES (?, ?, ?, 'active')
                """,
                (self.first_patient_id, self.CONFLICT_DEVICE_ID, now),
            )
            self.conflict_session_id = conflict_session.lastrowid

    def tearDown(self):
        self.temporary_directory.cleanup()

    def invoke_link(self, device_id, username):
        return self.runner.invoke(
            args=[
                "link-device-owner",
                "--device-id", device_id,
                "--username", username,
            ]
        )

    def device_owner(self, device_id):
        with self.app.app_context(), open_database() as connection:
            row = connection.execute(
                "SELECT owner_user_id FROM devices WHERE device_id = ?",
                (device_id,),
            ).fetchone()
        return row["owner_user_id"] if row else None

    def test_cli_links_an_unowned_device_to_an_active_user(self):
        result = self.invoke_link(self.CLAIMABLE_DEVICE_ID, "cli-owner-two")

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("Device ownership linked.", result.output)
        self.assertEqual(self.device_owner(self.CLAIMABLE_DEVICE_ID), self.second_user_id)

    def test_cli_relink_to_the_same_user_is_idempotent(self):
        result = self.invoke_link(self.OWNED_DEVICE_ID, "cli-owner-one")

        self.assertEqual(result.exit_code, 0, result.output)
        self.assertIn("already linked to this account", result.output)
        self.assertEqual(self.device_owner(self.OWNED_DEVICE_ID), self.first_user_id)

    def test_cli_rejects_a_device_owned_by_another_user(self):
        result = self.invoke_link(self.OWNED_DEVICE_ID, "cli-owner-two")

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("already linked to another account", result.output)
        self.assertEqual(self.device_owner(self.OWNED_DEVICE_ID), self.first_user_id)

    def test_cli_rejects_a_user_who_already_owns_a_device(self):
        result = self.invoke_link(self.CLAIMABLE_DEVICE_ID, "cli-owner-one")

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("already linked to another device", result.output)
        self.assertIsNone(self.device_owner(self.CLAIMABLE_DEVICE_ID))

    def test_cli_rejects_a_conflicting_active_legacy_session(self):
        result = self.invoke_link(self.CONFLICT_DEVICE_ID, "cli-owner-two")

        self.assertNotEqual(result.exit_code, 0)
        self.assertIn("End the conflicting legacy session", result.output)
        self.assertIsNone(self.device_owner(self.CONFLICT_DEVICE_ID))

    def test_cli_rejects_missing_device_and_invalid_user_states(self):
        cases = (
            ("missing-device", "cli-owner-two", "Device not found"),
            (self.CLAIMABLE_DEVICE_ID, "missing-user", "Active user account not found"),
            (self.CLAIMABLE_DEVICE_ID, "cli-inactive-owner", "Active user account not found"),
            (self.CLAIMABLE_DEVICE_ID, "cli-no-patient", "Active user account not found"),
            (self.CLAIMABLE_DEVICE_ID, "invalid username!", "Invalid username"),
        )

        for device_id, username, expected_error in cases:
            with self.subTest(device_id=device_id, username=username):
                result = self.invoke_link(device_id, username)
                self.assertNotEqual(result.exit_code, 0)
                self.assertIn(expected_error, result.output)
                self.assertIsNone(self.device_owner(self.CLAIMABLE_DEVICE_ID))

    def test_cli_claim_does_not_modify_existing_measurement_history(self):
        now = utc_now().isoformat()
        with self.app.app_context(), open_database() as connection:
            historical_session = connection.execute(
                """
                INSERT INTO measurement_sessions (
                    patient_id, device_id, started_at, ended_at, status
                ) VALUES (?, ?, ?, ?, 'completed')
                """,
                (self.first_patient_id, "legacy-history-device", now, now),
            )
            connection.execute(
                """
                INSERT INTO measurements (
                    device_id, bpm, spo2, demo, received_at, patient_id, session_id
                ) VALUES (?, ?, ?, 0, ?, ?, ?)
                """,
                (
                    "legacy-history-device", 71.5, 97.5, now,
                    self.first_patient_id, historical_session.lastrowid,
                ),
            )
            history_before = connection.execute(
                "SELECT * FROM measurements ORDER BY id"
            ).fetchall()

        result = self.invoke_link(self.CLAIMABLE_DEVICE_ID, "cli-owner-two")
        self.assertEqual(result.exit_code, 0, result.output)

        with self.app.app_context(), open_database() as connection:
            history_after = connection.execute(
                "SELECT * FROM measurements ORDER BY id"
            ).fetchall()
        self.assertEqual([tuple(row) for row in history_after], [tuple(row) for row in history_before])

    def test_esp32_mock_posts_to_the_claimed_users_patient_and_is_isolated(self):
        link_result = self.invoke_link(self.CLAIMABLE_DEVICE_ID, "cli-owner-two")
        self.assertEqual(link_result.exit_code, 0, link_result.output)
        headers = {"Authorization": f"Bearer {self.CLAIMABLE_DEVICE_KEY}"}

        session_response = self.client.get(
            f"/api/device/measurement-session?device_id={self.CLAIMABLE_DEVICE_ID}",
            headers=headers,
        )
        self.assertEqual(session_response.status_code, 200)
        session_id = session_response.get_json()["session_id"]

        measurement_response = self.client.post(
            "/api/measurements",
            headers=headers,
            json={
                "device_id": self.CLAIMABLE_DEVICE_ID,
                "bpm": 72.6,
                "spo2": 98.1,
                "demo": True,
                "session_id": session_id,
            },
        )
        self.assertEqual(measurement_response.status_code, 200)

        with self.app.app_context(), open_database() as connection:
            session = connection.execute(
                "SELECT device_id, patient_id, status FROM measurement_sessions WHERE id = ?",
                (session_id,),
            ).fetchone()
            measurement = connection.execute(
                """
                SELECT device_id, bpm, spo2, patient_id, session_id
                FROM measurements ORDER BY id DESC LIMIT 1
                """
            ).fetchone()

        self.assertEqual(session["device_id"], self.CLAIMABLE_DEVICE_ID)
        self.assertEqual(session["patient_id"], self.second_patient_id)
        self.assertEqual(session["status"], "active")
        self.assertEqual(measurement["device_id"], self.CLAIMABLE_DEVICE_ID)
        self.assertAlmostEqual(measurement["bpm"], 72.6)
        self.assertAlmostEqual(measurement["spo2"], 98.1)
        self.assertEqual(measurement["patient_id"], self.second_patient_id)
        self.assertEqual(measurement["session_id"], session_id)

        owner_login = self.client.post(
            "/api/auth/login",
            json={"username": "cli-owner-two", "password": "test-cli-owner-two-password"},
        )
        self.assertEqual(owner_login.status_code, 200)
        owner_history = self.client.get("/api/measurements?limit=100")
        self.assertEqual(owner_history.status_code, 200)
        self.assertEqual(len(owner_history.get_json()), 1)
        self.assertEqual(owner_history.get_json()[0]["device_id"], self.CLAIMABLE_DEVICE_ID)

        self.client.post("/api/auth/logout", json={})
        other_login = self.client.post(
            "/api/auth/login",
            json={"username": "cli-owner-one", "password": "test-cli-owner-one-password"},
        )
        self.assertEqual(other_login.status_code, 200)
        other_history = self.client.get("/api/measurements?limit=100")
        self.assertEqual(other_history.status_code, 200)
        self.assertEqual(other_history.get_json(), [])


class LegacyMigrationDryRunTest(unittest.TestCase):
    def test_stage1_backup_migrates_on_a_temporary_copy_without_data_changes(self):
        project_root = Path(__file__).resolve().parents[1]
        backups = sorted((project_root / "backup").glob("health_monitor_stage1_*.db"))
        self.assertTrue(backups, "Stage 1 backup is required for the migration dry run")
        source_backup = backups[-1]
        source_hash_before = hashlib.sha256(source_backup.read_bytes()).hexdigest()

        with tempfile.TemporaryDirectory() as directory:
            migrated_copy = Path(directory) / "legacy-migration-copy.db"
            shutil.copy2(source_backup, migrated_copy)

            connection = sqlite3.connect(migrated_copy)
            try:
                measurements_before = connection.execute(
                    "SELECT * FROM measurements ORDER BY id"
                ).fetchall()
                sessions_before = connection.execute(
                    "SELECT * FROM measurement_sessions ORDER BY id"
                ).fetchall()
                counts_before = {
                    table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    for table in ("measurements", "measurement_sessions", "users", "patients", "devices")
                }
            finally:
                connection.close()

            initialize_database(migrated_copy)

            connection = sqlite3.connect(migrated_copy)
            try:
                device_columns = {
                    row[1] for row in connection.execute("PRAGMA table_info(devices)")
                }
                indexes = {
                    row[1] for row in connection.execute("PRAGMA index_list(measurement_sessions)")
                }
                measurements_after = connection.execute(
                    "SELECT * FROM measurements ORDER BY id"
                ).fetchall()
                sessions_after = connection.execute(
                    "SELECT * FROM measurement_sessions ORDER BY id"
                ).fetchall()
                counts_after = {
                    table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                    for table in ("measurements", "measurement_sessions", "users", "patients", "devices")
                }
                owner_values = connection.execute(
                    "SELECT owner_user_id FROM devices"
                ).fetchall()
                integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
                foreign_key_violations = connection.execute("PRAGMA foreign_key_check").fetchall()
            finally:
                connection.close()

        self.assertEqual(counts_before, counts_after)
        self.assertEqual(counts_after["measurements"], 172)
        self.assertEqual(counts_after["measurement_sessions"], 23)
        self.assertEqual(counts_after["users"], 4)
        self.assertEqual(counts_after["patients"], 4)
        self.assertEqual(counts_after["devices"], 1)
        self.assertEqual(measurements_before, measurements_after)
        self.assertEqual(sessions_before, sessions_after)
        self.assertIn("owner_user_id", device_columns)
        self.assertIn("one_active_measurement_session_per_device", indexes)
        self.assertTrue(all(value[0] is None for value in owner_values))
        self.assertEqual(integrity, "ok")
        self.assertEqual(foreign_key_violations, [])
        self.assertEqual(
            hashlib.sha256(source_backup.read_bytes()).hexdigest(),
            source_hash_before,
        )


if __name__ == "__main__":
    unittest.main()
