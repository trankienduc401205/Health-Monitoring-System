import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from werkzeug.security import generate_password_hash

from server import create_app, open_database, utc_now


PROJECT_ROOT = Path(__file__).resolve().parents[1]
APP_JS = PROJECT_ROOT / "static" / "app.js"
DASHBOARD_TEMPLATE = PROJECT_ROOT / "templates" / "patient_dashboard.html"


class DashboardUiSourceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.javascript = APP_JS.read_text(encoding="utf-8")
        cls.template = DASHBOARD_TEMPLATE.read_text(encoding="utf-8")

    def test_dashboard_exposes_latest_device_chart_history_and_ai_elements(self):
        required_ids = (
            "latest-bpm", "latest-spo2", "latest-time",
            "dashboard-device-status", "latest-device-id",
            "bpm-chart", "spo2-chart", "user-history-body",
            "ai-bpm-label", "ai-spo2-label", "ai-analysis-time",
        )
        for element_id in required_ids:
            self.assertIn(f'id="{element_id}"', self.template)

    def test_measurement_datetime_uses_exact_vietnamese_format(self):
        self.assertIn('timeZone: "Asia/Ho_Chi_Minh"', self.javascript)
        self.assertIn('second: "2-digit"', self.javascript)
        self.assertIn(
            '`${parts.day}/${parts.month}/${parts.year} ${parts.hour}:${parts.minute}:${parts.second}`',
            self.javascript,
        )
        self.assertIn("function formatVietnamMeasurementDateTime(value)", self.javascript)
        self.assertIn(
            "formatVietnamMeasurementDateTime(item.received_at)",
            self.javascript,
        )
        self.assertIn(
            "formatVietnamMeasurementDateTime(latest.received_at)",
            self.javascript,
        )

    def test_chart_uses_compact_vietnam_time_and_chronological_points(self):
        self.assertIn(
            '`${parts.hour}:${parts.minute}`',
            self.javascript,
        )
        self.assertIn(".sort((left, right) => left.time - right.time)", self.javascript)
        self.assertNotIn(".slice(-30)", self.javascript)
        self.assertIn("const MAX_CHART_DISPLAY_POINTS = 360", self.javascript)

    def test_chart_time_range_filter_is_shared_and_defaults_to_24_hours(self):
        for value in ("1h", "24h", "7d"):
            self.assertIn(f'data-chart-range="{value}"', self.template)
        self.assertIn('data-chart-range="24h" aria-pressed="true"', self.template)
        self.assertIn('let selectedChartRange = "24h"', self.javascript)
        self.assertIn('/api/measurements?range=${encodeURIComponent(selectedChartRange)}', self.javascript)
        self.assertEqual(self.template.count('id="chart-range-filter"'), 1)

    def test_chart_time_range_labels_are_bilingual(self):
        for key in ("charts.rangeLabel", "charts.range1h", "charts.range24h", "charts.range7d"):
            self.assertEqual(self.javascript.count(f'"{key}"'), 2)

    def test_ai_period_labels_are_bilingual_and_share_chart_selection(self):
        for key in ("ai.period.1h", "ai.period.24h", "ai.period.7d"):
            self.assertEqual(self.javascript.count(f'"{key}"'), 2)
        self.assertEqual(self.javascript.count('"ai.latestData":'), 2)
        self.assertIn('id="ai-analysis-period"', self.template)
        self.assertIn("Phân tích trong 24 giờ gần nhất", self.template)
        self.assertIn(
            '`/api/user/ai-trends?range=${encodeURIComponent(requestedRange)}`',
            self.javascript,
        )
        self.assertIn('statusClass = payload?.range ? "analyzed" : "new-data"', self.javascript)
        self.assertIn('t("ai.latestData"', self.javascript)

    def test_ai_range_requests_ignore_rapid_switch_stale_responses(self):
        self.assertIn("let aiRangeRequestId = 0", self.javascript)
        self.assertIn("const requestId = ++aiRangeRequestId", self.javascript)
        self.assertIn(
            "requestId !== aiRangeRequestId || requestedRange !== selectedChartRange",
            self.javascript,
        )
        self.assertIn("loadUserAiTrends(undefined, nextRange)", self.javascript)

    def test_chart_filters_invalid_values_and_has_empty_and_error_states(self):
        self.assertIn("Number.isFinite(point.value) && Number.isFinite(point.time)", self.javascript)
        self.assertIn('metric === "bpm"', self.javascript)
        self.assertIn('point.value >= 0 && point.value <= 100', self.javascript)
        self.assertIn('svg.removeAttribute("hidden")', self.javascript)
        self.assertGreaterEqual(
            self.javascript.count('svg.setAttribute("hidden", "")'),
            2,
        )
        self.assertIn("function renderMeasurementLoadError()", self.javascript)
        self.assertIn("if (!points.length)", self.javascript)

    def test_ai_labels_data_status_and_disclaimer_are_present(self):
        for label in (
            "INCREASING", "DECREASING", "STABLE",
            "FLUCTUATING", "INSUFFICIENT_DATA",
        ):
            self.assertIn(f"{label}:", self.javascript)
        self.assertIn('"ai.dataEnough"', self.javascript)
        self.assertIn('"ai.dataInsufficient"', self.javascript)
        self.assertIn('id="ai-bpm-data-status"', self.template)
        self.assertIn('id="ai-spo2-data-status"', self.template)
        self.assertIn("Kết quả AI chỉ mang tính tham khảo", self.template)

    def test_ai_refreshes_for_new_measurement_and_once_at_staleness_boundary(self):
        self.assertIn("const AI_STALE_AFTER_MS = 10 * 60 * 1000", self.javascript)
        self.assertIn("Math.min(...windowEndTimes) + AI_STALE_AFTER_MS", self.javascript)
        self.assertIn("const aiRefreshDue = Number.isFinite(userAiRefreshAt)", self.javascript)
        self.assertIn("if (measurementChanged)", self.javascript)
        self.assertIn("loadUserAiTrends(signal)", self.javascript)
        self.assertIn("if (!measurementChanged && aiRefreshDue)", self.javascript)

    def test_connection_error_and_polling_recovery_paths_are_present(self):
        self.assertIn("function renderUserConnectionError()", self.javascript)
        self.assertIn("renderUserConnectionError();", self.javascript)
        self.assertIn("const historyUninitialized = userLastMeasurementId === undefined", self.javascript)
        self.assertIn("beginPolling(loadUserMonitoring)", self.javascript)


class DashboardApiCompatibilityTest(unittest.TestCase):
    PASSWORD = "test-only-dashboard-ui-password"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "dashboard-ui.db"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-only-dashboard-ui-secret",
            "DATABASE": self.database,
            "WTF_CSRF_ENABLED": False,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
        })
        self.client = self.app.test_client()
        now = utc_now().isoformat()

        with self.app.app_context(), open_database() as connection:
            own_patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('UI-P001', 'Dashboard User', ?)
            """, (now,))
            self.own_patient_id = own_patient.lastrowid
            other_patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('UI-P002', 'Other Dashboard User', ?)
            """, (now,))
            self.other_patient_id = other_patient.lastrowid

            own_user = connection.execute("""
                INSERT INTO users
                    (username, password_hash, role, is_active, created_at, patient_id)
                VALUES (?, ?, 'patient', 1, ?, ?)
            """, (
                "dashboard-user",
                generate_password_hash(self.PASSWORD, method="scrypt"),
                now,
                self.own_patient_id,
            ))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (own_user.lastrowid, self.own_patient_id),
            )

            connection.execute("""
                INSERT INTO measurements
                    (device_id, bpm, spo2, demo, received_at, patient_id)
                VALUES ('ui-own-device', 72, 98, 1, ?, ?)
            """, (now, self.own_patient_id))
            connection.execute("""
                INSERT INTO measurements
                    (device_id, bpm, spo2, demo, received_at, patient_id)
                VALUES ('ui-other-device', 91, 94, 1, ?, ?)
            """, (now, self.other_patient_id))

    def tearDown(self):
        self.temporary_directory.cleanup()

    def login(self):
        return self.client.post("/api/auth/login", json={
            "username": "dashboard-user",
            "password": self.PASSWORD,
        })

    def test_dashboard_apis_require_authentication(self):
        for path in (
            "/api/user/profile",
            "/api/user/monitoring",
            "/api/measurements?limit=100",
            "/api/user/ai-trends",
        ):
            self.assertEqual(self.client.get(path).status_code, 401, path)

    def test_measurement_and_monitoring_contract_remain_patient_scoped(self):
        self.assertEqual(self.login().status_code, 200)

        history = self.client.get("/api/measurements?limit=100")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(len(history.get_json()), 1)
        self.assertEqual(history.get_json()[0]["device_id"], "ui-own-device")
        self.assertEqual(set(history.get_json()[0]), {
            "id", "device_id", "bpm", "spo2", "demo", "received_at",
        })

        monitoring = self.client.get("/api/user/monitoring")
        self.assertEqual(monitoring.status_code, 200)
        body = monitoring.get_json()
        self.assertEqual(body["patient_id"], self.own_patient_id)
        self.assertEqual(body["latest"]["device_id"], "ui-own-device")
        self.assertNotEqual(body["latest"]["device_id"], "ui-other-device")


class DashboardTimeRangeApiTest(unittest.TestCase):
    PASSWORD = "test-only-dashboard-range-password"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database = Path(self.temporary_directory.name) / "dashboard-ranges.db"
        self.app = create_app({
            "TESTING": True,
            "SECRET_KEY": "test-only-dashboard-range-secret",
            "DATABASE": self.database,
            "WTF_CSRF_ENABLED": False,
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
        })
        self.client = self.app.test_client()
        self.now = utc_now()

        with self.app.app_context(), open_database() as connection:
            own_patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('RANGE-P001', 'Range User', ?)
            """, (self.now.isoformat(),))
            self.own_patient_id = own_patient.lastrowid
            other_patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES ('RANGE-P002', 'Other Range User', ?)
            """, (self.now.isoformat(),))
            other_patient_id = other_patient.lastrowid
            own_user = connection.execute("""
                INSERT INTO users
                    (username, password_hash, role, is_active, created_at, patient_id)
                VALUES (?, ?, 'patient', 1, ?, ?)
            """, (
                "range-user",
                generate_password_hash(self.PASSWORD, method="scrypt"),
                self.now.isoformat(),
                self.own_patient_id,
            ))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (own_user.lastrowid, self.own_patient_id),
            )

            self.own_timestamps = []
            for index, age in enumerate((
                timedelta(minutes=1),
                timedelta(minutes=30),
                timedelta(hours=2),
                timedelta(days=2),
                timedelta(days=8),
            )):
                timestamp = (self.now - age).isoformat()
                self.own_timestamps.append(timestamp)
                connection.execute("""
                    INSERT INTO measurements
                        (device_id, bpm, spo2, demo, received_at, patient_id)
                    VALUES (?, ?, ?, 1, ?, ?)
                """, (
                    f"range-own-{index}",
                    70 + index,
                    99 - index,
                    timestamp,
                    self.own_patient_id,
                ))
            connection.execute("""
                INSERT INTO measurements
                    (device_id, bpm, spo2, demo, received_at, patient_id)
                VALUES ('range-other-device', 120, 90, 1, ?, ?)
            """, ((self.now - timedelta(minutes=1)).isoformat(), other_patient_id))

        response = self.client.post("/api/auth/login", json={
            "username": "range-user",
            "password": self.PASSWORD,
        })
        self.assertEqual(response.status_code, 200)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_time_ranges_are_patient_scoped_chronological_and_complete(self):
        expected_counts = {"1h": 2, "24h": 3, "7d": 4}
        for chart_range, expected_count in expected_counts.items():
            with self.subTest(chart_range=chart_range):
                response = self.client.get(f"/api/measurements?range={chart_range}")
                self.assertEqual(response.status_code, 200)
                measurements = response.get_json()
                self.assertEqual(len(measurements), expected_count)
                self.assertTrue(all(item["device_id"].startswith("range-own-") for item in measurements))
                timestamps = [item["received_at"] for item in measurements]
                self.assertEqual(timestamps, sorted(timestamps, reverse=True))

    def test_invalid_time_range_fails_closed(self):
        response = self.client.get("/api/measurements?range=30d")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.get_json()["error"], "invalid_measurement_range")

    def test_seven_day_query_is_not_limited_to_thirty_measurements(self):
        with self.app.app_context(), open_database() as connection:
            for index in range(120):
                received_at = self.now - timedelta(hours=index + 3)
                connection.execute("""
                    INSERT INTO measurements
                        (device_id, bpm, spo2, demo, received_at, patient_id)
                    VALUES ('range-own-bulk', ?, ?, 1, ?, ?)
                """, (
                    60 + (index % 30),
                    95 + (index % 5),
                    received_at.isoformat(),
                    self.own_patient_id,
                ))

        response = self.client.get("/api/measurements?range=7d")
        self.assertEqual(response.status_code, 200)
        measurements = response.get_json()
        self.assertGreater(len(measurements), 30)
        self.assertLessEqual(len(measurements), 337)
        self.assertTrue(all(item["bpm"] > 0 and item["spo2"] > 0 for item in measurements))


if __name__ == "__main__":
    unittest.main()
