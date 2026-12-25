from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from werkzeug.security import generate_password_hash

import server


class AiTimeRangeIntegrationTest(unittest.TestCase):
    PASSWORD = "test-only-ai-range-password"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "ai-time-ranges.db"
        server._trend_analyzer = None
        server._trend_analyzer_cache_key = None
        self.app = server.create_app({
            "TESTING": True,
            "SECRET_KEY": "test-only-ai-range-secret",
            "DATABASE": self.database,
            "WTF_CSRF_ENABLED": False,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
            "AI_TRENDS_MODE": "synthetic",
        })
        self.client = self.app.test_client()
        self.now = datetime(2026, 11, 5, 12, 0, tzinfo=timezone.utc)

        with self.app.app_context(), server.open_database() as connection:
            own_patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('AI-RANGE-P001', 'AI Range User', ?)
            """, (self.now.isoformat(),))
            self.own_patient_id = own_patient.lastrowid
            other_patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('AI-RANGE-P002', 'Other AI Range User', ?)
            """, (self.now.isoformat(),))
            self.other_patient_id = other_patient.lastrowid
            user = connection.execute("""
                INSERT INTO users
                    (username, password_hash, role, is_active, created_at, patient_id)
                VALUES (?, ?, 'patient', 1, ?, ?)
            """, (
                "ai-range-user",
                generate_password_hash(self.PASSWORD, method="scrypt"),
                self.now.isoformat(),
                self.own_patient_id,
            ))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (user.lastrowid, self.own_patient_id),
            )

        response = self.client.post("/api/auth/login", json={
            "username": "ai-range-user",
            "password": self.PASSWORD,
        })
        self.assertEqual(response.status_code, 200)

    def tearDown(self):
        server._trend_analyzer = None
        server._trend_analyzer_cache_key = None
        self.temporary_directory.cleanup()

    def insert_measurements(
            self,
            patient_id,
            ages,
            bpm_values,
            spo2_values,
            *,
            separate_sessions=True,
    ):
        with self.app.app_context(), server.open_database() as connection:
            shared_session_id = None
            if not separate_sessions:
                session = connection.execute("""
                    INSERT INTO measurement_sessions
                        (patient_id, device_id, started_at, status)
                    VALUES (?, ?, ?, 'completed')
                """, (
                    patient_id,
                    f"ai-range-device-{patient_id}",
                    (self.now - max(ages)).isoformat(),
                ))
                shared_session_id = session.lastrowid

            for index, age in enumerate(ages):
                timestamp = self.now - age
                session_id = shared_session_id
                device_id = (
                    f"ai-range-device-{patient_id}"
                    if shared_session_id is not None
                    else f"ai-range-device-{patient_id}-{index}"
                )
                if session_id is None:
                    session = connection.execute("""
                        INSERT INTO measurement_sessions
                            (patient_id, device_id, started_at, ended_at, status)
                        VALUES (?, ?, ?, ?, 'completed')
                    """, (
                        patient_id,
                        device_id,
                        timestamp.isoformat(),
                        timestamp.isoformat(),
                    ))
                    session_id = session.lastrowid
                connection.execute("""
                    INSERT INTO measurements (
                        device_id, bpm, spo2, demo, received_at,
                        patient_id, session_id
                    ) VALUES (?, ?, ?, 1, ?, ?, ?)
                """, (
                    device_id,
                    bpm_values[index],
                    spo2_values[index],
                    timestamp.isoformat(),
                    patient_id,
                    session_id,
                ))

    def get_range(self, chart_range):
        with patch("server.utc_now", return_value=self.now):
            return self.client.get(f"/api/user/ai-trends?range={chart_range}")

    @staticmethod
    def one_hour_ages():
        return [timedelta(minutes=value) for value in (57, 51, 45, 39, 33, 27, 21, 15, 9, 3)]

    def test_one_hour_uses_multiple_sessions_and_keeps_metrics_independent(self):
        ages = self.one_hour_ages()
        self.insert_measurements(
            self.own_patient_id,
            ages,
            list(range(70, 80)),
            [98.0 - 0.3 * index for index in range(10)],
        )
        self.insert_measurements(
            self.other_patient_id,
            ages,
            list(range(120, 110, -1)),
            [90.0 + 0.5 * index for index in range(10)],
        )

        response = self.get_range("1h")
        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["range"], "1h")
        self.assertEqual(body["bpm"]["label"], "INCREASING")
        self.assertEqual(body["spo2"]["label"], "DECREASING")
        self.assertEqual(body["bpm"]["raw_sample_count"], 10)
        self.assertEqual(body["bpm"]["representative_count"], 10)
        self.assertEqual(body["bpm"]["session_count"], 10)

    def test_24_hour_historical_data_is_classified_without_live_freshness_gate(self):
        ages = [timedelta(hours=22.8 - 2.4 * index) for index in range(10)]
        self.insert_measurements(
            self.own_patient_id,
            ages,
            list(range(65, 75)),
            [97.0] * 10,
        )

        body = self.get_range("24h").get_json()
        self.assertEqual(body["bpm"]["label"], "INCREASING")
        self.assertIn(
            body["spo2"]["label"],
            {"INCREASING", "DECREASING", "STABLE", "FLUCTUATING"},
        )
        self.assertIsNone(body["spo2"]["reason"])
        self.assertGreater(body["bpm"]["data_age_seconds"], 3600)
        self.assertIsNotNone(body["bpm"]["newest_measurement_at"])
        self.assertNotEqual(body["bpm"]["reason"], "stale_data")

    def test_seven_day_range_meets_span_and_local_date_coverage(self):
        ages = [timedelta(days=6.65 - 0.7 * index) for index in range(10)]
        self.insert_measurements(
            self.own_patient_id,
            ages,
            list(range(70, 80)),
            [96.0 + 0.2 * index for index in range(10)],
        )

        body = self.get_range("7d").get_json()
        self.assertEqual(body["bpm"]["label"], "INCREASING")
        self.assertEqual(body["bpm"]["representative_count"], 10)
        self.assertGreaterEqual(body["bpm"]["occupied_periods"], 5)
        self.assertGreaterEqual(body["bpm"]["observed_span_seconds"], 5 * 86400)

    def test_coverage_failure_does_not_force_classification(self):
        ages = [timedelta(minutes=value) for value in (55, 54, 53, 20, 19, 18)]
        self.insert_measurements(
            self.own_patient_id,
            ages,
            list(range(70, 76)),
            [97.0] * 6,
            separate_sessions=False,
        )

        body = self.get_range("1h").get_json()
        self.assertEqual(body["bpm"]["label"], "INSUFFICIENT_DATA")
        self.assertEqual(body["bpm"]["reason"], "insufficient_time_coverage")

    def test_representative_failure_is_distinct_from_raw_sample_failure(self):
        ages = [timedelta(minutes=value) for value in (57, 56, 35, 34, 5, 4)]
        self.insert_measurements(
            self.own_patient_id,
            ages,
            list(range(70, 76)),
            [97.0] * 6,
            separate_sessions=False,
        )

        body = self.get_range("1h").get_json()
        self.assertEqual(body["bpm"]["raw_sample_count"], 6)
        self.assertLess(body["bpm"]["representative_count"], 6)
        self.assertEqual(body["bpm"]["reason"], "insufficient_representatives")

    def test_invalid_values_are_filtered_independently_per_metric(self):
        ages = self.one_hour_ages()
        self.insert_measurements(
            self.own_patient_id,
            ages,
            list(range(70, 80)),
            [97.0] * 5 + [101.0] * 5,
        )

        body = self.get_range("1h").get_json()
        self.assertEqual(body["bpm"]["label"], "INCREASING")
        self.assertEqual(body["spo2"]["label"], "INSUFFICIENT_DATA")
        self.assertEqual(body["spo2"]["raw_sample_count"], 5)
        self.assertEqual(body["spo2"]["reason"], "insufficient_valid_samples")

    def test_invalid_range_fails_closed(self):
        response = self.get_range("30d")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json(), {"error": "invalid_measurement_range"})


if __name__ == "__main__":
    unittest.main()
