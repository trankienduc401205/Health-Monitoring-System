import sqlite3
import tempfile
import unittest
from pathlib import Path

import local_health_monitor_runtime as runtime
import server


class AdminProvisioningOverflowTest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "synthetic.db"
        server.initialize_database(self.database)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def role_counts(self):
        connection = sqlite3.connect(self.database)
        try:
            return dict(connection.execute(
                "SELECT role, COUNT(*) FROM users GROUP BY role"
            ).fetchall())
        finally:
            connection.close()

    def test_out_of_range_telegram_identity_is_rejected_before_database_write(self):
        visible = iter(("overflow-admin",))
        hidden = iter((str(1 << 63), "810001"))

        with self.assertRaisesRegex(
            runtime.PersistentRuntimeError,
            "ADMIN_TELEGRAM_IDENTITY_OUT_OF_RANGE",
        ):
            runtime.provision_admin_account(
                server,
                self.database,
                input_fn=lambda _prompt: next(visible),
                secret_fn=lambda _prompt: next(hidden),
            )

        self.assertEqual(self.role_counts().get("admin", 0), 0)

    def test_signed_64_bit_telegram_identities_can_be_persisted(self):
        visible = iter(("boundary-admin", "VERIFIED"))
        hidden = iter((
            str(runtime.SQLITE_INTEGER_MAX),
            str(runtime.SQLITE_INTEGER_MAX - 1),
            "Boundary-Admin-Password-2026",
            "Boundary-Admin-Password-2026",
        ))

        result = runtime.provision_admin_account(
            server,
            self.database,
            input_fn=lambda _prompt: next(visible),
            secret_fn=lambda _prompt: next(hidden),
        )

        self.assertEqual(result, "ADMIN_PROVISIONED")
        self.assertEqual(self.role_counts().get("admin"), 1)


if __name__ == "__main__":
    unittest.main()
