import unittest
from datetime import datetime, timedelta, timezone

from ai_trends import (
    DECREASING,
    FLUCTUATING,
    INCREASING,
    INSUFFICIENT_DATA,
    MIN_SAMPLE_COUNT,
    MODEL_RANDOM_SEED,
    STABLE,
    STALENESS_THRESHOLD,
    TrendAnalyzer,
    generate_synthetic_evaluation_examples,
    generate_synthetic_training_examples,
)


class TrendAnalyzerTests(unittest.TestCase):
    NOW = datetime(2026, 11, 3, 12, 0, tzinfo=timezone.utc)

    @classmethod
    def setUpClass(cls):
        cls.analyzer = TrendAnalyzer().train()

    def measurements(
        self,
        *,
        bpm=None,
        spo2=None,
        session_id=7,
        end_time=None,
    ):
        bpm_values = list(bpm) if bpm is not None else []
        spo2_values = list(spo2) if spo2 is not None else []
        count = max(len(bpm_values), len(spo2_values))
        final_time = end_time or (self.NOW - timedelta(seconds=30))
        start_time = final_time - timedelta(seconds=30 * (count - 1))
        rows = []
        for index in range(count):
            row = {
                "id": index + 1,
                "session_id": session_id,
                "received_at": (start_time + timedelta(seconds=30 * index)).isoformat(),
            }
            if index < len(bpm_values):
                row["bpm"] = bpm_values[index]
            if index < len(spo2_values):
                row["spo2"] = spo2_values[index]
            rows.append(row)
        return rows

    def analyze(self, rows, **kwargs):
        return self.analyzer.analyze(rows, now=self.NOW, **kwargs)

    def test_training_is_explicit_and_models_are_independent(self):
        analyzer = TrendAnalyzer()
        self.assertFalse(analyzer.is_trained)
        self.assertIsNot(analyzer.bpm_classifier, analyzer.spo2_classifier)
        self.assertEqual(analyzer.bpm_classifier.random_state, MODEL_RANDOM_SEED)
        self.assertEqual(analyzer.spo2_classifier.random_state, MODEL_RANDOM_SEED + 1)

    def test_bpm_classifier_covers_all_four_trend_classes(self):
        cases = {
            INCREASING: [70, 71, 72, 73, 74, 75],
            DECREASING: [75, 74, 73, 72, 71, 70],
            STABLE: [72.0, 72.2, 71.9, 72.1, 72.0, 72.1],
            FLUCTUATING: [70, 76, 69, 77, 68, 76],
        }
        for expected, values in cases.items():
            with self.subTest(expected=expected):
                result = self.analyze(self.measurements(bpm=values))
                self.assertEqual(result["bpm"]["label"], expected)

    def test_spo2_classifier_covers_all_four_trend_classes(self):
        cases = {
            INCREASING: [96.0, 96.3, 96.6, 96.9, 97.2, 97.5],
            DECREASING: [98.0, 97.7, 97.4, 97.1, 96.8, 96.5],
            STABLE: [97.0, 97.1, 97.0, 96.9, 97.0, 97.1],
            FLUCTUATING: [96.0, 98.0, 95.5, 98.0, 95.5, 97.8],
        }
        for expected, values in cases.items():
            with self.subTest(expected=expected):
                result = self.analyze(self.measurements(spo2=values))
                self.assertEqual(result["spo2"]["label"], expected)

    def test_insufficient_data_is_rule_based(self):
        rows = self.measurements(bpm=[70, 71, 72, 73, 74])
        result = self.analyze(rows)
        self.assertEqual(result["bpm"]["label"], INSUFFICIENT_DATA)
        self.assertEqual(result["bpm"]["sample_count"], MIN_SAMPLE_COUNT - 1)
        self.assertEqual(result["bpm"]["reason"], "insufficient_valid_samples")

    def test_stale_window_returns_insufficient_data(self):
        rows = self.measurements(
            bpm=[70, 71, 72, 73, 74, 75],
            end_time=self.NOW - STALENESS_THRESHOLD - timedelta(seconds=1),
        )
        result = self.analyze(rows)
        self.assertEqual(result["bpm"]["label"], INSUFFICIENT_DATA)
        self.assertEqual(result["bpm"]["reason"], "stale_data")

    def test_invalid_missing_and_duplicate_values_are_handled_safely(self):
        rows = self.measurements(bpm=[70, 71, 72, 73, 74, 75])
        duplicate = dict(rows[-1], id=100, bpm=76)
        rows.extend([
            duplicate,
            {
                "id": 101,
                "session_id": 7,
                "received_at": (self.NOW - timedelta(seconds=10)).isoformat(),
                "bpm": float("nan"),
            },
            {
                "id": 102,
                "session_id": 7,
                "received_at": (self.NOW - timedelta(seconds=5)).isoformat(),
            },
        ])
        result = self.analyze(reversed(rows))
        self.assertEqual(result["bpm"]["label"], INCREASING)
        self.assertEqual(result["bpm"]["sample_count"], 6)

    def test_samples_from_different_sessions_are_never_combined(self):
        older_session = self.measurements(
            bpm=[70, 71, 72, 73, 74],
            session_id=10,
            end_time=self.NOW - timedelta(minutes=2),
        )
        newer_session = self.measurements(
            bpm=[80, 81],
            session_id=11,
        )
        result = self.analyze(older_session + newer_session)
        self.assertEqual(result["session_id"], 11)
        self.assertEqual(result["bpm"]["label"], INSUFFICIENT_DATA)
        self.assertEqual(result["bpm"]["sample_count"], 2)

    def test_explicit_session_selection_remains_isolated(self):
        selected = self.measurements(
            bpm=[70, 71, 72, 73, 74, 75],
            session_id=20,
            end_time=self.NOW - timedelta(minutes=2),
        )
        other = self.measurements(bpm=[90, 80], session_id=21)
        result = self.analyze(selected + other, session_id=20)
        self.assertEqual(result["session_id"], 20)
        self.assertEqual(result["bpm"]["label"], INCREASING)
        self.assertEqual(result["bpm"]["sample_count"], 6)

    def test_invalid_bpm_does_not_block_spo2_inference(self):
        rows = self.measurements(
            bpm=["bad"] * 6,
            spo2=[96.0, 96.3, 96.6, 96.9, 97.2, 97.5],
        )
        result = self.analyze(rows)
        self.assertEqual(result["bpm"]["label"], INSUFFICIENT_DATA)
        self.assertEqual(result["spo2"]["label"], INCREASING)

    def test_bpm_and_spo2_can_report_opposite_trends(self):
        rows = self.measurements(
            bpm=[70, 71, 72, 73, 74, 75],
            spo2=[98.0, 97.7, 97.4, 97.1, 96.8, 96.5],
        )
        result = self.analyze(rows)
        self.assertEqual(result["bpm"]["label"], INCREASING)
        self.assertEqual(result["spo2"]["label"], DECREASING)

    def test_naive_timestamps_are_rejected(self):
        rows = self.measurements(bpm=[70, 71, 72, 73, 74, 75])
        for row in rows:
            row["received_at"] = row["received_at"].replace("+00:00", "")
        result = self.analyze(rows)
        self.assertIsNone(result["session_id"])
        self.assertEqual(result["bpm"]["label"], INSUFFICIENT_DATA)
        self.assertEqual(result["bpm"]["reason"], "no_valid_session")

    def test_training_and_evaluation_partitions_are_separate(self):
        for metric in ("bpm", "spo2"):
            with self.subTest(metric=metric):
                training = generate_synthetic_training_examples(metric)
                evaluation = generate_synthetic_evaluation_examples(metric)
                self.assertNotEqual(training, evaluation)
                self.assertTrue(training)
                self.assertTrue(evaluation)


if __name__ == "__main__":
    unittest.main()
