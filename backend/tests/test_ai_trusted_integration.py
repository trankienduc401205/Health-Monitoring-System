"""Isolated Flask integration tests for the approved real AI-V2 artifact.

The artifact path must be supplied explicitly through
``HEALTH_MONITOR_TEST_AI_ARTIFACT_PATH``.  Every test creates its own temporary
SQLite database before ``create_app`` is called.  Flask's network server and
all external integrations remain disabled.
"""

from __future__ import annotations

from datetime import timedelta
import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from werkzeug.security import generate_password_hash

import server
from ai_trend_artifact import (
    APPROVED_ARTIFACT_FILENAME,
    APPROVED_ARTIFACT_SHA256,
)
from ai_trends import TRAINED_LABELS


class TrustedArtifactFlaskIntegrationTest(unittest.TestCase):
    PASSWORD = "test-only-trusted-ai-password"
    EXPECTED_SHA256 = (
        "1ae5e13a9415ed0f10eabced79bf1e94c6fb439655ae28889ea828be9fd8c742"
    )

    def setUp(self):
        if os.environ.get("AI_TRENDS_MODE") != "trusted_artifact":
            self.fail("AI_TRENDS_MODE must explicitly select trusted_artifact")

        configured_path = os.environ.get("HEALTH_MONITOR_TEST_AI_ARTIFACT_PATH")
        if not configured_path:
            self.fail("HEALTH_MONITOR_TEST_AI_ARTIFACT_PATH is required")
        self.artifact_path = Path(configured_path)
        self._validate_artifact_precondition()

        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = (
            Path(self.temporary_directory.name).resolve()
            / "ai-trusted-integration.db"
        )
        self._assert_safe_temporary_database_path()
        self.assertFalse(self.database.exists())

        server._trend_analyzer = None
        server._trend_analyzer_cache_key = None

        test_config = {
            "TESTING": True,
            "SECRET_KEY": "test-only-trusted-ai-flask-secret",
            "DATABASE": self.database,
            "WTF_CSRF_ENABLED": False,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
            "TELEGRAM_BOT_TOKEN": None,
            "TELEGRAM_BOT_USERNAME": None,
            "TELEGRAM_WEBHOOK_SECRET": None,
            "TELEGRAM_MESSAGE_SENDER": self._forbidden_external_sender,
            "EMAIL_OTP_SENDER": self._forbidden_external_sender,
            "SMTP_HOST": None,
            "SMTP_USERNAME": None,
            "SMTP_PASSWORD": None,
            "SMTP_FROM": None,
            "OTP_HMAC_SECRET": "test-only-trusted-ai-otp-secret",
            "AI_TRENDS_MODE": "trusted_artifact",
            "AI_TRENDS_ARTIFACT_PATH": str(self.artifact_path),
        }

        # The database path is fixed in test_config before the factory can
        # initialize any schema.  The spy proves the factory receives only
        # this per-test temporary path.
        with patch(
            "server.initialize_database",
            wraps=server.initialize_database,
        ) as initialize_database:
            self.app = server.create_app(test_config)
        initialize_database.assert_called_once_with(self.database)
        self.assertEqual(Path(self.app.config["DATABASE"]), self.database)

        self.client = self.app.test_client()
        self._seed_accounts()

    def tearDown(self):
        server._trend_analyzer = None
        server._trend_analyzer_cache_key = None
        if hasattr(self, "temporary_directory"):
            self.temporary_directory.cleanup()

    @staticmethod
    def _forbidden_external_sender(*_args, **_kwargs):
        raise AssertionError("external sender must not be called")

    def _validate_artifact_precondition(self):
        self.assertTrue(self.artifact_path.is_absolute())
        self.assertEqual(self.artifact_path.name, APPROVED_ARTIFACT_FILENAME)
        self.assertEqual(APPROVED_ARTIFACT_SHA256, self.EXPECTED_SHA256)
        self.assertTrue(self.artifact_path.is_file())
        self.assertFalse(self.artifact_path.is_symlink())

        digest = hashlib.sha256()
        with self.artifact_path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
        self.assertEqual(digest.hexdigest(), self.EXPECTED_SHA256)

    def _assert_safe_temporary_database_path(self):
        project_production = (
            Path(server.__file__).resolve().with_name("health_monitor.db")
        )
        staging = Path(
            "D:/HealthMonitor-Staging/health_monitor_staging.db"
        ).resolve()
        candidate = self.database.resolve()
        self.assertNotEqual(candidate, project_production)
        self.assertNotEqual(candidate, staging)
        self.assertTrue(
            candidate.is_relative_to(Path(self.temporary_directory.name).resolve())
        )

    def _seed_accounts(self):
        now = server.utc_now().isoformat()
        with self.app.app_context(), server.open_database() as connection:
            own_patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('TRUSTED-AI-P001', 'Trusted AI Test User', ?)
            """, (now,))
            self.own_patient_id = own_patient.lastrowid

            other_patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('TRUSTED-AI-P002', 'Other Trusted AI User', ?)
            """, (now,))
            self.other_patient_id = other_patient.lastrowid

            own_user = connection.execute("""
                INSERT INTO users
                    (username, password_hash, role, is_active, created_at, patient_id)
                VALUES (?, ?, 'patient', 1, ?, ?)
            """, (
                "trusted-ai-user",
                generate_password_hash(self.PASSWORD, method="scrypt"),
                now,
                self.own_patient_id,
            ))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (own_user.lastrowid, self.own_patient_id),
            )

            other_user = connection.execute("""
                INSERT INTO users
                    (username, password_hash, role, is_active, created_at, patient_id)
                VALUES (?, ?, 'patient', 1, ?, ?)
            """, (
                "other-trusted-ai-user",
                generate_password_hash("test-only-other-password", method="scrypt"),
                now,
                self.other_patient_id,
            ))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (other_user.lastrowid, self.other_patient_id),
            )

    def login(self):
        return self.client.post("/api/auth/login", json={
            "username": "trusted-ai-user",
            "password": self.PASSWORD,
        })

    def insert_session(
        self,
        patient_id,
        bpm_values,
        spo2_values,
        *,
        end_time=None,
    ):
        count = max(len(bpm_values), len(spo2_values))
        end_time = end_time or (server.utc_now() - timedelta(seconds=5))
        start_time = end_time - timedelta(seconds=20 * max(0, count - 1))
        device_id = f"trusted-ai-device-{patient_id}"

        with self.app.app_context(), server.open_database() as connection:
            session = connection.execute("""
                INSERT INTO measurement_sessions
                    (patient_id, device_id, started_at, status)
                VALUES (?, ?, ?, 'completed')
            """, (patient_id, device_id, start_time.isoformat()))
            session_id = session.lastrowid

            for index in range(count):
                timestamp = start_time + timedelta(seconds=20 * index)
                connection.execute("""
                    INSERT INTO measurements (
                        device_id, bpm, spo2, demo, received_at,
                        patient_id, session_id
                    ) VALUES (?, ?, ?, 1, ?, ?, ?)
                """, (
                    device_id,
                    bpm_values[index] if index < len(bpm_values) else None,
                    spo2_values[index] if index < len(spo2_values) else None,
                    timestamp.isoformat(),
                    patient_id,
                    session_id,
                ))
        return session_id

    def test_authenticated_request_with_fresh_bpm_and_spo2(self):
        session_id = self.insert_session(
            self.own_patient_id,
            [70, 71, 72, 73, 74, 75],
            [98.0, 97.7, 97.4, 97.1, 96.8, 96.5],
        )
        self.assertEqual(self.login().status_code, 200)
        response = self.client.get("/api/user/ai-trends")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["status"], "analyzed")
        self.assertEqual(body["session_id"], session_id)
        self.assertIn(body["bpm"]["label"], TRAINED_LABELS)
        self.assertIn(body["spo2"]["label"], TRAINED_LABELS)
        self.assertEqual(body["bpm"]["sample_count"], 6)
        self.assertEqual(body["spo2"]["sample_count"], 6)

    def test_trusted_artifact_classifies_time_distributed_multi_session_range(self):
        now = server.utc_now()
        ages = (57, 51, 45, 39, 33, 27, 21, 15, 9, 3)
        with self.app.app_context(), server.open_database() as connection:
            for index, age_minutes in enumerate(ages):
                timestamp = now - timedelta(minutes=age_minutes)
                device_id = f"trusted-range-device-{index}"
                session = connection.execute("""
                    INSERT INTO measurement_sessions
                        (patient_id, device_id, started_at, ended_at, status)
                    VALUES (?, ?, ?, ?, 'completed')
                """, (
                    self.own_patient_id,
                    device_id,
                    timestamp.isoformat(),
                    timestamp.isoformat(),
                ))
                connection.execute("""
                    INSERT INTO measurements (
                        device_id, bpm, spo2, demo, received_at,
                        patient_id, session_id
                    ) VALUES (?, ?, ?, 1, ?, ?, ?)
                """, (
                    device_id,
                    70 + index,
                    98.0 - 0.3 * index,
                    timestamp.isoformat(),
                    self.own_patient_id,
                    session.lastrowid,
                ))

        self.assertEqual(self.login().status_code, 200)
        body = self.client.get("/api/user/ai-trends?range=1h").get_json()
        self.assertIn(body["bpm"]["label"], TRAINED_LABELS)
        self.assertIn(body["spo2"]["label"], TRAINED_LABELS)
        self.assertEqual(body["bpm"]["representative_count"], 10)
        self.assertEqual(body["bpm"]["session_count"], 10)

    def test_no_measurements_returns_insufficient_data(self):
        self.assertEqual(self.login().status_code, 200)
        body = self.client.get("/api/user/ai-trends").get_json()
        self.assertEqual(body["bpm"]["label"], "INSUFFICIENT_DATA")
        self.assertEqual(body["spo2"]["label"], "INSUFFICIENT_DATA")
        self.assertEqual(body["bpm"]["sample_count"], 0)
        self.assertEqual(body["spo2"]["sample_count"], 0)

    def test_fewer_than_six_measurements_returns_insufficient_data(self):
        self.insert_session(
            self.own_patient_id,
            [70, 71, 72, 73, 74],
            [98, 98, 97, 97, 97],
        )
        self.assertEqual(self.login().status_code, 200)
        body = self.client.get("/api/user/ai-trends").get_json()
        self.assertEqual(body["bpm"]["label"], "INSUFFICIENT_DATA")
        self.assertEqual(body["bpm"]["reason"], "insufficient_valid_samples")
        self.assertEqual(body["bpm"]["sample_count"], 5)

    def test_stale_measurements_return_rule_based_fallback(self):
        self.insert_session(
            self.own_patient_id,
            [70, 71, 72, 73, 74, 75],
            [98, 98, 97, 97, 96, 96],
            end_time=server.utc_now() - timedelta(minutes=11),
        )
        self.assertEqual(self.login().status_code, 200)
        body = self.client.get("/api/user/ai-trends").get_json()
        self.assertEqual(body["bpm"]["label"], "INSUFFICIENT_DATA")
        self.assertEqual(body["spo2"]["label"], "INSUFFICIENT_DATA")
        self.assertEqual(body["bpm"]["reason"], "stale_data")
        self.assertEqual(body["spo2"]["reason"], "stale_data")

    def test_latest_session_is_not_combined_with_older_session(self):
        self.insert_session(
            self.own_patient_id,
            [70, 71, 72, 73, 74, 75],
            [98, 98, 98, 97, 97, 97],
        )
        latest_session = self.insert_session(
            self.own_patient_id,
            [80, 81],
            [96, 96],
        )
        self.assertEqual(self.login().status_code, 200)
        body = self.client.get("/api/user/ai-trends").get_json()
        self.assertEqual(body["session_id"], latest_session)
        self.assertEqual(body["bpm"]["sample_count"], 2)
        self.assertEqual(body["bpm"]["label"], "INSUFFICIENT_DATA")

    def test_patient_ownership_isolation(self):
        own_session = self.insert_session(
            self.own_patient_id,
            [70, 71, 72, 73, 74, 75],
            [98, 98, 97, 97, 96, 96],
        )
        self.insert_session(
            self.other_patient_id,
            [90, 88, 86, 84, 82, 80],
            [94, 95, 94, 95, 94, 95],
        )
        self.assertEqual(self.login().status_code, 200)
        body = self.client.get("/api/user/ai-trends").get_json()
        self.assertEqual(body["session_id"], own_session)
        self.assertEqual(body["bpm"]["sample_count"], 6)

    def test_api_json_response_contract_is_unchanged(self):
        self.insert_session(
            self.own_patient_id,
            [70, 71, 72, 73, 74, 75],
            [98, 98, 97, 97, 96, 96],
        )
        self.assertEqual(self.login().status_code, 200)
        response = self.client.get("/api/user/ai-trends")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(set(body), {
            "status", "analyzed_at", "session_id", "bpm", "spo2",
        })
        expected_metric_keys = {
            "label",
            "sample_count",
            "reason",
            "window_started_at",
            "window_ended_at",
        }
        self.assertEqual(set(body["bpm"]), expected_metric_keys)
        self.assertEqual(set(body["spo2"]), expected_metric_keys)

    def test_missing_artifact_returns_503_without_fallback(self):
        missing = (
            Path(self.temporary_directory.name)
            / APPROVED_ARTIFACT_FILENAME
        )
        self.assertFalse(missing.exists())
        self.app.config["AI_TRENDS_ARTIFACT_PATH"] = str(missing)
        server._trend_analyzer = None
        server._trend_analyzer_cache_key = None

        self.assertEqual(self.login().status_code, 200)
        with patch("ai_trends.TrendAnalyzer.train") as synthetic_train:
            response = self.client.get("/api/user/ai-trends")
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.get_json(), {"error": "ai_unavailable"})
        synthetic_train.assert_not_called()

    def test_synthetic_training_is_never_invoked_in_trusted_mode(self):
        self.insert_session(
            self.own_patient_id,
            [70, 71, 72, 73, 74, 75],
            [98, 98, 97, 97, 96, 96],
        )
        self.assertEqual(self.login().status_code, 200)
        with patch(
            "ai_trends.TrendAnalyzer.train",
            side_effect=AssertionError("synthetic training must not run"),
        ) as synthetic_train:
            response = self.client.get("/api/user/ai-trends")
        self.assertEqual(response.status_code, 200)
        synthetic_train.assert_not_called()
        self.assertEqual(server._trend_analyzer_cache_key, (
            "trusted_artifact",
            str(self.artifact_path),
        ))


if __name__ == "__main__":
    unittest.main()
