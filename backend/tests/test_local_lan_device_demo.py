import hashlib
import importlib
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import local_lan_device_demo as lan_demo


class LocalLanDeviceDemoTest(unittest.TestCase):
    DEVICE_ID = "esp32-lan-test-01"
    DEVICE_KEY = "test-only-lan-device-key-0123456789-ABCDEFG"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.temp_root = Path(self.temporary_directory.name).resolve()
        self.artifact = self.temp_root / "health_monitor_trends_v2.joblib"
        self.artifact.write_bytes(b"isolated-test-artifact-bytes")
        self.artifact_sha256 = hashlib.sha256(self.artifact.read_bytes()).hexdigest()
        self.server = importlib.import_module("server")
        self.server._trend_analyzer = None
        self.server._trend_analyzer_cache_key = None

    def tearDown(self):
        self.server._trend_analyzer = None
        self.server._trend_analyzer_cache_key = None
        self.temporary_directory.cleanup()

    def runtime(self):
        return lan_demo.isolated_demo_runtime(
            device_id=self.DEVICE_ID,
            api_key=self.DEVICE_KEY,
            artifact_path=self.artifact,
            artifact_sha256=self.artifact_sha256,
            temp_root=self.temp_root,
            server_module=self.server,
        )

    @staticmethod
    def bearer(key):
        return {"Authorization": f"Bearer {key}"}

    def test_private_lan_host_validation_requires_locally_assigned_address(self):
        probe = MagicMock()
        socket_factory = MagicMock(return_value=probe)
        selected = lan_demo.validate_private_lan_host(
            "192.168.50.20",
            socket_factory=socket_factory,
        )
        self.assertEqual(selected, "192.168.50.20")
        probe.bind.assert_called_once_with(("192.168.50.20", 0))
        probe.close.assert_called_once_with()

        for invalid in ("127.0.0.1", "0.0.0.0", "8.8.8.8", "169.254.1.2", "::1"):
            with self.subTest(host=invalid):
                with self.assertRaises(ValueError):
                    lan_demo.validate_private_lan_host(invalid, socket_factory=socket_factory)

    def test_production_staging_paths_and_database_overrides_are_rejected(self):
        workspace = self.temp_root / "workspace"
        workspace.mkdir()
        for protected in lan_demo.PROTECTED_DATABASE_PATHS:
            with self.subTest(path=protected):
                with self.assertRaises(RuntimeError):
                    lan_demo.validate_database_path(protected, workspace)
        with self.assertRaisesRegex(RuntimeError, "DATABASE_CONFIGURATION_OVERRIDE"):
            lan_demo.validate_no_database_overrides({"DATABASE": "synthetic-value"})
        with self.assertRaisesRegex(RuntimeError, "DATABASE_CONFIGURATION_OVERRIDE"):
            lan_demo.validate_no_database_overrides({
                "HEALTH_MONITOR_STAGING_DATABASE": "synthetic-value"
            })

    def test_isolated_database_initializes_only_expected_empty_tables(self):
        with self.runtime() as runtime:
            self.assertTrue(runtime.database.is_file())
            self.assertTrue(runtime.database.is_relative_to(runtime.workspace))
            self.assertEqual(Path(runtime.app.config["DATABASE"]), runtime.database)
            self.assertEqual(runtime.app.config["AI_TRENDS_MODE"], "trusted_artifact")
            with runtime.app.app_context(), self.server.open_database() as connection:
                counts = {
                    table: connection.execute(
                        f"SELECT COUNT(*) FROM {table}"
                    ).fetchone()[0]
                    for table in (
                        "users",
                        "patients",
                        "devices",
                        "measurement_sessions",
                        "measurements",
                    )
                }
            self.assertEqual(counts, {
                "users": 1,
                "patients": 1,
                "devices": 1,
                "measurement_sessions": 0,
                "measurements": 0,
            })

    def test_synthetic_user_patient_and_device_ownership_are_linked(self):
        with self.runtime() as runtime:
            with runtime.app.app_context(), self.server.open_database() as connection:
                row = connection.execute("""
                    SELECT d.device_id, d.is_active, d.owner_user_id,
                           u.username, u.patient_id, u.is_active AS user_active,
                           p.account_id
                    FROM devices AS d
                    JOIN users AS u ON u.id = d.owner_user_id
                    JOIN patients AS p ON p.id = u.patient_id
                """).fetchone()
            self.assertEqual(row["device_id"], self.DEVICE_ID)
            self.assertTrue(bool(row["is_active"]))
            self.assertTrue(bool(row["user_active"]))
            self.assertEqual(row["username"], lan_demo.DEMO_USERNAME)
            self.assertEqual(row["owner_user_id"], row["account_id"])
            self.assertIsNotNone(row["patient_id"])

            client = runtime.app.test_client()
            csrf_response = client.get("/api/auth/csrf")
            self.assertEqual(csrf_response.status_code, 200)
            csrf_token = csrf_response.get_json()["csrf_token"]
            login = client.post(
                "/api/auth/login",
                headers={"X-CSRFToken": csrf_token},
                json={
                    "username": runtime.username,
                    "password": runtime.password,
                },
            )
            self.assertEqual(login.status_code, 200)

    def test_device_api_key_is_stored_only_as_sha256(self):
        with self.runtime() as runtime:
            expected_hash = hashlib.sha256(self.DEVICE_KEY.encode("utf-8")).hexdigest()
            with runtime.app.app_context(), self.server.open_database() as connection:
                stored = connection.execute(
                    "SELECT api_key_hash FROM devices WHERE device_id = ?",
                    (self.DEVICE_ID,),
                ).fetchone()["api_key_hash"]
            self.assertEqual(stored, expected_hash)
            self.assertNotEqual(stored, self.DEVICE_KEY)
            self.assertNotIn(self.DEVICE_KEY, runtime.app.config.values())

    def test_session_get_and_measurement_post_use_existing_device_contract(self):
        with self.runtime() as runtime:
            client = runtime.app.test_client()
            session_response = client.get(
                f"/api/device/measurement-session?device_id={self.DEVICE_ID}",
                headers=self.bearer(self.DEVICE_KEY),
            )
            self.assertEqual(session_response.status_code, 200)
            session_id = session_response.get_json()["session_id"]

            measurement_response = client.post(
                "/api/measurements",
                headers=self.bearer(self.DEVICE_KEY),
                json={
                    "device_id": self.DEVICE_ID,
                    "bpm": 76.4,
                    "spo2": 97.2,
                    "demo": False,
                    "session_id": session_id,
                },
            )
            self.assertEqual(measurement_response.status_code, 200)
            self.assertEqual(measurement_response.get_json()["status"], "received")

            with runtime.app.app_context(), self.server.open_database() as connection:
                measurement = connection.execute("""
                    SELECT device_id, bpm, spo2, demo, patient_id, session_id
                    FROM measurements
                """).fetchone()
                outbox_count = connection.execute(
                    "SELECT COUNT(*) FROM google_sheets_outbox"
                ).fetchone()[0]
            self.assertEqual(measurement["device_id"], self.DEVICE_ID)
            self.assertAlmostEqual(measurement["bpm"], 76.4)
            self.assertAlmostEqual(measurement["spo2"], 97.2)
            self.assertEqual(measurement["demo"], 0)
            self.assertEqual(measurement["session_id"], session_id)
            self.assertIsNotNone(measurement["patient_id"])
            self.assertEqual(outbox_count, 1)

    def test_external_integrations_are_disabled_and_never_called(self):
        with patch.object(
            self.server,
            "start_google_sheets_worker",
            side_effect=AssertionError("Google worker must remain disabled"),
        ) as google_worker, patch.object(
            self.server.urllib.request,
            "urlopen",
            side_effect=AssertionError("HTTP API must not be called"),
        ) as urlopen, patch.object(
            self.server.smtplib,
            "SMTP",
            side_effect=AssertionError("SMTP must not be called"),
        ) as smtp, patch.object(
            self.server.smtplib,
            "SMTP_SSL",
            side_effect=AssertionError("SMTP SSL must not be called"),
        ) as smtp_ssl:
            with self.runtime() as runtime:
                response = runtime.app.test_client().get(
                    f"/api/device/measurement-session?device_id={self.DEVICE_ID}",
                    headers=self.bearer(self.DEVICE_KEY),
                )
                self.assertEqual(response.status_code, 200)
                self.assertFalse(runtime.app.config["GOOGLE_SHEETS_SYNC_ENABLED"])
                with self.assertRaisesRegex(RuntimeError, "EXTERNAL_INTEGRATION_DISABLED"):
                    runtime.app.config["TELEGRAM_MESSAGE_SENDER"]("chat", "message")
                with self.assertRaisesRegex(RuntimeError, "EXTERNAL_INTEGRATION_DISABLED"):
                    runtime.app.config["EMAIL_OTP_SENDER"]("address", "message")
        google_worker.assert_not_called()
        urlopen.assert_not_called()
        smtp.assert_not_called()
        smtp_ssl.assert_not_called()

    def test_google_sheets_requires_explicit_complete_opt_in(self):
        credentials = self.temp_root / "service-account.json"
        credentials.write_text('{"synthetic": true}', encoding="utf-8")
        sheet_id = "a" * 44

        disabled = lan_demo.validate_google_sheets_options(enabled=False)
        self.assertFalse(disabled.enabled)
        with self.assertRaises(ValueError):
            lan_demo.validate_google_sheets_options(
                enabled=False,
                credentials_path=credentials,
                sheet_id=sheet_id,
            )
        with self.assertRaises(ValueError):
            lan_demo.validate_google_sheets_options(enabled=True)

        enabled = lan_demo.validate_google_sheets_options(
            enabled=True,
            credentials_path=credentials,
            sheet_id=sheet_id,
        )
        self.assertTrue(enabled.enabled)
        self.assertEqual(enabled.credentials_path, credentials.resolve())
        self.assertEqual(enabled.sheet_id, sheet_id)

    def test_managed_google_worker_is_stopped_before_context_exit(self):
        credentials = self.temp_root / "service-account.json"
        credentials.write_text('{"synthetic": true}', encoding="utf-8")
        options = lan_demo.validate_google_sheets_options(
            enabled=True,
            credentials_path=credentials,
            sheet_id="b" * 44,
        )
        thread = MagicMock()
        thread.is_alive.return_value = False
        synchronizer = MagicMock()
        starter = MagicMock(return_value=(synchronizer, thread))
        service_builder = MagicMock()

        with lan_demo.managed_google_sheets_worker(
            self.temp_root / "synthetic.db",
            options,
            worker_starter=starter,
            service_builder=service_builder,
        ) as yielded:
            self.assertIs(yielded, synchronizer)
            stop_event = starter.call_args.kwargs["stop_event"]
            self.assertFalse(stop_event.is_set())

        self.assertTrue(stop_event.is_set())
        thread.join.assert_called_once_with(timeout=30)
        thread.is_alive.assert_called_once_with()
        synchronizer.release_lease.assert_called_once_with()
        starter.assert_called_once()
        service_factory = starter.call_args.kwargs["service_factory"]
        self.assertIs(service_factory.func, service_builder)
        self.assertEqual(service_factory.args, (credentials.resolve(),))

    def test_trusted_ai_artifact_hash_is_validated_without_loading(self):
        accepted = lan_demo.validate_artifact(self.artifact, self.artifact_sha256)
        self.assertEqual(accepted, self.artifact.resolve())
        with self.assertRaisesRegex(RuntimeError, "AI_ARTIFACT_HASH_MISMATCH"):
            lan_demo.validate_artifact(self.artifact, "0" * 64)

        with self.runtime() as runtime:
            self.assertEqual(runtime.app.config["AI_TRENDS_MODE"], "trusted_artifact")
            self.assertEqual(
                Path(runtime.app.config["AI_TRENDS_ARTIFACT_PATH"]),
                self.artifact.resolve(),
            )
            self.assertIsNone(self.server._trend_analyzer)

    def test_graceful_context_exit_removes_temporary_workspace(self):
        with self.runtime() as runtime:
            workspace = runtime.workspace
            database = runtime.database
            self.assertTrue(workspace.is_dir())
            self.assertTrue(database.is_file())
        self.assertFalse(database.exists())
        self.assertFalse(workspace.exists())

    def test_device_authentication_failure_cases_do_not_create_sessions(self):
        with self.runtime() as runtime:
            client = runtime.app.test_client()
            path = f"/api/device/measurement-session?device_id={self.DEVICE_ID}"
            missing = client.get(path)
            wrong = client.get(path, headers=self.bearer("x" * 40))
            unknown = client.get(
                "/api/device/measurement-session?device_id=unknown-device",
                headers=self.bearer(self.DEVICE_KEY),
            )
            self.assertEqual(missing.status_code, 401)
            self.assertEqual(wrong.status_code, 403)
            self.assertEqual(unknown.status_code, 403)
            with runtime.app.app_context(), self.server.open_database() as connection:
                session_count = connection.execute(
                    "SELECT COUNT(*) FROM measurement_sessions"
                ).fetchone()[0]
                measurement_count = connection.execute(
                    "SELECT COUNT(*) FROM measurements"
                ).fetchone()[0]
            self.assertEqual(session_count, 0)
            self.assertEqual(measurement_count, 0)


if __name__ == "__main__":
    unittest.main()
