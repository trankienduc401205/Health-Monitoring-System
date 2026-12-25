import hashlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from flask import Flask
import joblib
from sklearn.tree import DecisionTreeClassifier

import server
from ai_trend_artifact import (
    APPROVED_AI_TRENDS_SHA256,
    TrustedArtifactError,
    _load_trusted_artifact,
)
from ai_trends import FEATURE_NAMES, TRAINED_LABELS, TrendAnalyzer


class TrustedArtifactLoaderTest(unittest.TestCase):
    FILENAME = "health_monitor_trends_v2.joblib"

    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.directory = Path(self.temporary_directory.name)
        self.path = self.directory / self.FILENAME

    def tearDown(self):
        server._trend_analyzer = None
        server._trend_analyzer_cache_key = None
        self.temporary_directory.cleanup()

    @staticmethod
    def fitted_model():
        features = []
        labels = []
        for label_index, label in enumerate(TRAINED_LABELS):
            for repeat in range(2):
                features.append([
                    float(label_index * 10 + repeat + feature_index / 10)
                    for feature_index in range(len(FEATURE_NAMES))
                ])
                labels.append(label)
        return DecisionTreeClassifier(random_state=17).fit(features, labels)

    def artifact(self):
        models = {
            "bpm": self.fitted_model(),
            "spo2": self.fitted_model(),
        }
        return {
            "artifact_type": "health_monitor_trend_classifiers",
            "format_version": 2,
            "artifact_version": "2.0.0-real-esp32-rule-labels",
            "created_at_utc": "2026-11-03T00:00:00+00:00",
            "models": models,
            "feature_contract": {
                "feature_names": list(FEATURE_NAMES),
                "minimum_sample_count": 6,
                "maximum_window_size": 10,
                "window_lengths_used": [6, 7, 8, 9, 10],
                "extractor": "ai_trends.extract_features",
                "labeler": "ai_trends.label_sequence_by_rules",
                "trained_labels": list(TRAINED_LABELS),
                "insufficient_data": "rule-based fallback; not a trained class",
                "timestamp_policy": "explicit timezone required; ordered within post-collection group",
                "session_policy": "windows never cross session_id groups",
            },
            "model_parameters": {
                metric: model.get_params(deep=False)
                for metric, model in models.items()
            },
            "source": {
                "filename": "Health_data_measure (1).csv",
                "sha256": "a" * 64,
                "row_count": 5909,
                "group_count": 394,
                "group_size_minimum": 14,
                "group_size_maximum": 15,
                "sensor_origin": "synthetic fixture that mirrors reviewed metadata",
                "session_id_limitation": "test fixture grouping statement",
                "timezone": "Asia/Ho_Chi_Minh",
                "first_timestamp": "2026-10-04T00:00:00+07:00",
                "last_timestamp": "2026-10-10T23:59:59+07:00",
                "ai_trends_sha256": APPROVED_AI_TRENDS_SHA256,
                "old_serialized_model_loaded": False,
                "synthetic_training_data_used": False,
            },
            "split": {
                "train": "2026-10-04 through 2026-10-08 Asia/Ho_Chi_Minh",
                "validation": "2026-10-09 Asia/Ho_Chi_Minh",
                "test": "2026-10-10 Asia/Ho_Chi_Minh",
                "split_before_window_creation": True,
                "group_overlap_verified_absent": True,
            },
            "class_distributions": {"bpm": {}, "spo2": {}},
            "evaluation": {"bpm": {}, "spo2": {}},
            "limitations": ["Rule-derived labels are not clinical ground truth."],
            "runtime_versions": {
                "python": "3.13.18",
                "scikit_learn": "1.9.1",
                "pandas": "2.2.0",
                "numpy": "2.2.0",
                "joblib": "1.6.0",
            },
        }

    def write_artifact(self, artifact=None):
        joblib.dump(self.artifact() if artifact is None else artifact, self.path)
        payload = self.path.read_bytes()
        return hashlib.sha256(payload).hexdigest()

    def load_fixture(self, expected_hash=None):
        return _load_trusted_artifact(
            self.path,
            expected_sha256=expected_hash or hashlib.sha256(self.path.read_bytes()).hexdigest(),
            expected_filename=self.FILENAME,
        )

    def test_valid_fixture_injects_fitted_models_without_synthetic_training(self):
        self.write_artifact()
        with patch(
            "ai_trends.generate_synthetic_training_examples",
            side_effect=AssertionError("synthetic training must not run"),
        ):
            analyzer = self.load_fixture()
        self.assertIsInstance(analyzer, TrendAnalyzer)
        self.assertTrue(analyzer.is_trained)

    def test_loaded_models_preserve_independent_metric_inference(self):
        self.write_artifact()
        analyzer = self.load_fixture()
        now = datetime.now(timezone.utc)
        measurements = [
            {
                "id": index + 1,
                "session_id": 7,
                "received_at": now - timedelta(seconds=20 * (5 - index)),
                "bpm": 70 + index,
                "spo2": 98 - index * 0.3,
            }
            for index in range(6)
        ]
        result = analyzer.analyze(measurements, now=now, session_id=7)
        self.assertIn(result["bpm"]["label"], TRAINED_LABELS)
        self.assertIn(result["spo2"]["label"], TRAINED_LABELS)
        self.assertEqual(result["bpm"]["sample_count"], 6)
        self.assertEqual(result["spo2"]["sample_count"], 6)

    def test_loaded_models_keep_insufficient_and_stale_fallbacks_rule_based(self):
        self.write_artifact()
        analyzer = self.load_fixture()
        now = datetime.now(timezone.utc)
        insufficient = analyzer.analyze([
            {
                "id": index + 1,
                "session_id": 9,
                "received_at": now - timedelta(seconds=index),
                "bpm": 70 + index,
                "spo2": 97,
            }
            for index in range(5)
        ], now=now, session_id=9)
        self.assertEqual(insufficient["bpm"]["label"], "INSUFFICIENT_DATA")
        self.assertEqual(insufficient["bpm"]["reason"], "insufficient_valid_samples")

        stale_time = now - timedelta(minutes=11)
        stale = analyzer.analyze([
            {
                "id": index + 1,
                "session_id": 10,
                "received_at": stale_time - timedelta(seconds=5 - index),
                "bpm": 70 + index,
                "spo2": 97,
            }
            for index in range(6)
        ], now=now, session_id=10)
        self.assertEqual(stale["bpm"]["label"], "INSUFFICIENT_DATA")
        self.assertEqual(stale["bpm"]["reason"], "stale_data")

    def test_hash_mismatch_is_rejected_before_deserialization(self):
        self.write_artifact()
        with patch("ai_trend_artifact.joblib.load") as load_mock:
            with self.assertRaisesRegex(TrustedArtifactError, "SHA-256"):
                self.load_fixture("0" * 64)
        load_mock.assert_not_called()

    def test_relative_path_is_rejected(self):
        self.write_artifact()
        with self.assertRaisesRegex(TrustedArtifactError, "absolute"):
            _load_trusted_artifact(
                self.FILENAME,
                expected_sha256="0" * 64,
                expected_filename=self.FILENAME,
            )

    def test_historical_artifact_filename_is_rejected(self):
        with self.assertRaisesRegex(TrustedArtifactError, "historical"):
            _load_trusted_artifact(
                self.directory / "decision_tree_bpm_demo_v1.joblib",
                expected_sha256="0" * 64,
                expected_filename="decision_tree_bpm_demo_v1.joblib",
            )

    def test_symlink_is_rejected_when_supported(self):
        self.write_artifact()
        link = self.directory / "linked" / self.FILENAME
        link.parent.mkdir()
        try:
            link.symlink_to(self.path)
        except OSError as exc:
            self.skipTest(f"symlink creation is unavailable: {exc}")
        with self.assertRaisesRegex(TrustedArtifactError, "reparse"):
            _load_trusted_artifact(
                link,
                expected_sha256=hashlib.sha256(self.path.read_bytes()).hexdigest(),
                expected_filename=self.FILENAME,
            )

    def test_feature_order_mismatch_is_rejected(self):
        artifact = self.artifact()
        artifact["feature_contract"]["feature_names"] = list(reversed(FEATURE_NAMES))
        self.write_artifact(artifact)
        with self.assertRaisesRegex(TrustedArtifactError, "feature contract"):
            self.load_fixture()

    def test_unfitted_classifier_is_rejected(self):
        artifact = self.artifact()
        artifact["models"]["bpm"] = DecisionTreeClassifier()
        artifact["model_parameters"]["bpm"] = artifact["models"]["bpm"].get_params(
            deep=False
        )
        self.write_artifact(artifact)
        with self.assertRaisesRegex(TrustedArtifactError, "unfitted"):
            self.load_fixture()

    def test_classifier_with_missing_class_is_rejected(self):
        artifact = self.artifact()
        model = DecisionTreeClassifier().fit(
            [[float(index)] * len(FEATURE_NAMES) for index in range(3)],
            list(TRAINED_LABELS[:3]),
        )
        artifact["models"]["spo2"] = model
        artifact["model_parameters"]["spo2"] = model.get_params(deep=False)
        self.write_artifact(artifact)
        with self.assertRaisesRegex(TrustedArtifactError, "class labels"):
            self.load_fixture()

    def test_sample_window_contract_mismatch_is_rejected(self):
        artifact = self.artifact()
        artifact["feature_contract"]["minimum_sample_count"] = 5
        self.write_artifact(artifact)
        with self.assertRaisesRegex(TrustedArtifactError, "minimum_sample_count"):
            self.load_fixture()

    def test_synthetic_provenance_is_rejected(self):
        artifact = self.artifact()
        artifact["source"]["synthetic_training_data_used"] = True
        self.write_artifact(artifact)
        with self.assertRaisesRegex(TrustedArtifactError, "synthetic_training_data_used"):
            self.load_fixture()

    def test_trusted_mode_failure_does_not_fall_back_to_synthetic_training(self):
        app = Flask(__name__)
        app.config.update(
            AI_TRENDS_MODE="trusted_artifact",
            AI_TRENDS_ARTIFACT_PATH=str(self.path),
        )
        with app.app_context(), patch(
            "ai_trend_artifact.load_approved_trend_analyzer",
            side_effect=TrustedArtifactError("fixture rejected"),
        ), patch("ai_trends.TrendAnalyzer.train") as train_mock:
            with self.assertRaises(TrustedArtifactError):
                server.get_trend_analyzer()
        train_mock.assert_not_called()

    def test_trusted_mode_loader_is_cached_once(self):
        app = Flask(__name__)
        app.config.update(
            AI_TRENDS_MODE="trusted_artifact",
            AI_TRENDS_ARTIFACT_PATH=str(self.path),
        )
        analyzer = object()
        with app.app_context(), patch(
            "ai_trend_artifact.load_approved_trend_analyzer",
            return_value=analyzer,
        ) as load_mock:
            self.assertIs(server.get_trend_analyzer(), analyzer)
            self.assertIs(server.get_trend_analyzer(), analyzer)
        load_mock.assert_called_once_with(str(self.path))


if __name__ == "__main__":
    unittest.main()
