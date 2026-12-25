import hashlib
import sqlite3
import tempfile
import unittest
from pathlib import Path

from werkzeug.security import generate_password_hash

import local_health_monitor_runtime as runtime
import server


class AdminTelegramTransferTest(unittest.TestCase):
    PATIENT_IDENTITY = (710001, 810001)

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "synthetic.db"
        server.initialize_database(self.database)
        self._seed_patient_runtime()

    def tearDown(self):
        self.temporary_directory.cleanup()

    def _seed_patient_runtime(self):
        created_at = server.utc_now().isoformat()
        with server.open_database(self.database) as connection:
            patient = connection.execute(
                "INSERT INTO patients (patient_code, full_name, created_at) "
                "VALUES ('SYN-001', 'Synthetic Patient', ?)",
                (created_at,),
            )
            user = connection.execute("""
                INSERT INTO users (
                    username, password_hash, role, is_active,
                    created_at, patient_id
                ) VALUES ('patient-user', ?, 'patient', 1, ?, ?)
            """, (
                generate_password_hash("Synthetic-Patient-Password-2026", method="scrypt"),
                created_at,
                patient.lastrowid,
            ))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (user.lastrowid, patient.lastrowid),
            )
            connection.execute("""
                INSERT INTO devices (
                    device_id, api_key_hash, is_active, created_at, owner_user_id
                ) VALUES ('synthetic-device', ?, 1, ?, ?)
            """, (hashlib.sha256(b"synthetic-key").hexdigest(), created_at, user.lastrowid))
            session = connection.execute("""
                INSERT INTO measurement_sessions (
                    patient_id, device_id, started_at, status
                ) VALUES (?, 'synthetic-device', ?, 'active')
            """, (patient.lastrowid, created_at))
            connection.execute("""
                INSERT INTO measurements (
                    device_id, bpm, spo2, demo, received_at,
                    patient_id, session_id
                ) VALUES ('synthetic-device', 72, 98, 1, ?, ?, ?)
            """, (created_at, patient.lastrowid, session.lastrowid))
            connection.execute("""
                INSERT INTO telegram_accounts (
                    user_id, telegram_user_id, telegram_chat_id,
                    telegram_username, verified_at
                ) VALUES (?, ?, ?, NULL, ?)
            """, (user.lastrowid, *self.PATIENT_IDENTITY, created_at))
        self.patient_user_id = user.lastrowid

    def _snapshot(self):
        with server.open_database(self.database) as connection:
            return {
                "roles": connection.execute(
                    "SELECT role, COUNT(*) FROM users GROUP BY role ORDER BY role"
                ).fetchall(),
                "links": connection.execute(
                    "SELECT user_id, telegram_user_id, telegram_chat_id "
                    "FROM telegram_accounts ORDER BY user_id"
                ).fetchall(),
                "device": connection.execute(
                    "SELECT device_id, owner_user_id FROM devices"
                ).fetchall(),
                "sessions": connection.execute(
                    "SELECT id, patient_id, device_id, status FROM measurement_sessions"
                ).fetchall(),
                "measurements": connection.execute(
                    "SELECT patient_id, session_id, COUNT(*) FROM measurements "
                    "GROUP BY patient_id, session_id"
                ).fetchall(),
            }

    def _transfer(self, username="readonly-admin", identity=None):
        identity = identity or self.PATIENT_IDENTITY
        visible = iter((username, "TRANSFER VERIFIED"))
        hidden = iter((
            str(identity[0]),
            str(identity[1]),
            "Synthetic-Admin-Password-2026",
            "Synthetic-Admin-Password-2026",
        ))
        return runtime.provision_admin_account(
            server,
            self.database,
            input_fn=lambda _prompt: next(visible),
            secret_fn=lambda _prompt: next(hidden),
            transfer_existing_patient_telegram=True,
        )

    def test_successfully_creates_admin_and_transfers_existing_link(self):
        before = self._snapshot()
        result = self._transfer()
        self.assertEqual(result, "ADMIN_PROVISIONED")
        with server.open_database(self.database) as connection:
            patient = connection.execute(
                "SELECT id, patient_id, is_active FROM users WHERE id = ?",
                (self.patient_user_id,),
            ).fetchone()
            admin = connection.execute("""
                SELECT u.id, u.role, u.patient_id, t.telegram_user_id,
                       t.telegram_chat_id
                FROM users AS u
                JOIN telegram_accounts AS t ON t.user_id = u.id
                WHERE u.role = 'admin'
            """).fetchone()
            patient_links = connection.execute(
                "SELECT COUNT(*) FROM telegram_accounts WHERE user_id = ?",
                (self.patient_user_id,),
            ).fetchone()[0]
        self.assertTrue(bool(patient["is_active"]))
        self.assertIsNotNone(patient["patient_id"])
        self.assertEqual(admin["role"], "admin")
        self.assertIsNone(admin["patient_id"])
        self.assertEqual(
            (admin["telegram_user_id"], admin["telegram_chat_id"]),
            self.PATIENT_IDENTITY,
        )
        self.assertEqual(patient_links, 0)
        after = self._snapshot()
        self.assertEqual(after["device"], before["device"])
        self.assertEqual(after["sessions"], before["sessions"])
        self.assertEqual(after["measurements"], before["measurements"])

    def test_identity_mismatch_rolls_back_completely(self):
        before = self._snapshot()
        with self.assertRaisesRegex(
            runtime.PersistentRuntimeError,
            "ADMIN_TELEGRAM_IDENTITY_MISMATCH",
        ):
            self._transfer(identity=(710002, 810002))
        self.assertEqual(self._snapshot(), before)

    def test_existing_admin_conflict_preserves_everything(self):
        self._transfer()
        before = self._snapshot()
        with self.assertRaisesRegex(
            runtime.PersistentRuntimeError,
            "ADMIN_ALREADY_EXISTS",
        ):
            self._transfer(username="second-admin")
        self.assertEqual(self._snapshot(), before)

    def test_mid_transaction_transfer_failure_rolls_back_admin_insert(self):
        before = self._snapshot()
        with server.open_database(self.database) as connection:
            connection.execute("""
                CREATE TRIGGER synthetic_transfer_failure
                BEFORE UPDATE OF user_id ON telegram_accounts
                BEGIN
                    SELECT RAISE(ABORT, 'synthetic transfer failure');
                END
            """)
        with self.assertRaises(runtime.PersistentRuntimeError):
            self._transfer()
        with server.open_database(self.database) as connection:
            connection.execute("DROP TRIGGER synthetic_transfer_failure")
        self.assertEqual(self._snapshot(), before)


if __name__ == "__main__":
    unittest.main()
