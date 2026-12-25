"""Fail-closed loader for the one reviewed Health Monitor AI-V2 artifact.

``joblib`` loading is executable deserialization.  The public entry point in
this module therefore accepts only an explicit absolute path whose filename
and SHA-256 match the operator-approved artifact.  The verified bytes are
loaded from memory, then their complete application contract is validated.
"""

from __future__ import annotations

from datetime import datetime
import hashlib
import hmac
import io
import os
from pathlib import Path
import re
import stat
import sys
from typing import Any, Mapping

import joblib
import numpy as np
import sklearn
from sklearn.tree import DecisionTreeClassifier
from sklearn.utils.validation import check_is_fitted

from ai_trends import (
    FEATURE_NAMES,
    MIN_SAMPLE_COUNT,
    TRAINED_LABELS,
    WINDOW_SIZE,
    TrendAnalyzer,
)


APPROVED_ARTIFACT_FILENAME = "health_monitor_trends_v2.joblib"
APPROVED_ARTIFACT_SHA256 = (
    "1ae5e13a9415ed0f10eabced79bf1e94c6fb439655ae28889ea828be9fd8c742"
)
APPROVED_AI_TRENDS_SHA256 = (
    "a43d2c6eba39ce46270265128160d4f942929185f254eb961aea22676ed50c24"
)
HISTORICAL_ARTIFACT_FILENAME = "decision_tree_bpm_demo_v1.joblib"
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024

EXPECTED_ARTIFACT_TYPE = "health_monitor_trend_classifiers"
EXPECTED_FORMAT_VERSION = 2
EXPECTED_ARTIFACT_VERSION = "2.0.0-real-esp32-rule-labels"
EXPECTED_TRAINING_PYTHON = "3.13.18"
EXPECTED_SCIKIT_LEARN = "1.9.1"
EXPECTED_JOBLIB = "1.6.0"
EXPECTED_SOURCE_FILENAME = "Health_data_measure (1).csv"
EXPECTED_SOURCE_ROWS = 5909
EXPECTED_SOURCE_GROUPS = 394
EXPECTED_TIMEZONE = "Asia/Ho_Chi_Minh"

_HEX_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_EXPECTED_TOP_LEVEL_KEYS = frozenset({
    "artifact_type",
    "format_version",
    "artifact_version",
    "created_at_utc",
    "models",
    "feature_contract",
    "model_parameters",
    "source",
    "split",
    "class_distributions",
    "evaluation",
    "limitations",
    "runtime_versions",
})
_EXPECTED_FEATURE_KEYS = frozenset({
    "feature_names",
    "minimum_sample_count",
    "maximum_window_size",
    "window_lengths_used",
    "extractor",
    "labeler",
    "trained_labels",
    "insufficient_data",
    "timestamp_policy",
    "session_policy",
})
_EXPECTED_SOURCE_KEYS = frozenset({
    "filename",
    "sha256",
    "row_count",
    "group_count",
    "group_size_minimum",
    "group_size_maximum",
    "sensor_origin",
    "session_id_limitation",
    "timezone",
    "first_timestamp",
    "last_timestamp",
    "ai_trends_sha256",
    "old_serialized_model_loaded",
    "synthetic_training_data_used",
})
_EXPECTED_SPLIT_KEYS = frozenset({
    "train",
    "validation",
    "test",
    "split_before_window_creation",
    "group_overlap_verified_absent",
})
_EXPECTED_RUNTIME_VERSION_KEYS = frozenset({
    "python",
    "scikit_learn",
    "pandas",
    "numpy",
    "joblib",
})


class TrustedArtifactError(RuntimeError):
    """Raised when an artifact cannot satisfy the reviewed trust contract."""


def load_approved_trend_analyzer(artifact_path: str | os.PathLike[str]) -> TrendAnalyzer:
    """Load the single approved AI-V2 artifact from an explicit local path."""

    return _load_trusted_artifact(
        artifact_path,
        expected_sha256=APPROVED_ARTIFACT_SHA256,
        expected_filename=APPROVED_ARTIFACT_FILENAME,
    )


def _load_trusted_artifact(
    artifact_path: str | os.PathLike[str],
    *,
    expected_sha256: str,
    expected_filename: str,
) -> TrendAnalyzer:
    """Internal parameterized entry point used by isolated fixture tests."""

    try:
        path = _validate_artifact_path(artifact_path, expected_filename)
        payload = _read_bounded_regular_file(path)
        actual_sha256 = hashlib.sha256(payload).hexdigest()
        if not _valid_sha256(expected_sha256) or not hmac.compare_digest(
            actual_sha256, expected_sha256.lower()
        ):
            raise TrustedArtifactError("artifact SHA-256 is not approved")

        # Deserialization occurs only after the exact in-memory bytes pass the
        # approved SHA-256 check, avoiding a path-replacement race.
        artifact = joblib.load(io.BytesIO(payload))
        bpm_classifier, spo2_classifier = _validate_artifact(artifact)
        return TrendAnalyzer.from_pretrained(bpm_classifier, spo2_classifier)
    except TrustedArtifactError:
        raise
    except Exception as exc:
        raise TrustedArtifactError("trusted artifact validation failed") from exc


def _validate_artifact_path(
    artifact_path: str | os.PathLike[str], expected_filename: str
) -> Path:
    if not isinstance(artifact_path, (str, os.PathLike)):
        raise TrustedArtifactError("artifact path must be explicit")
    path = Path(artifact_path)
    if not path.is_absolute():
        raise TrustedArtifactError("artifact path must be absolute")
    if path.name.lower() == HISTORICAL_ARTIFACT_FILENAME.lower():
        raise TrustedArtifactError("historical artifact is not supported")
    if path.name != expected_filename:
        raise TrustedArtifactError("artifact filename is not approved")

    _reject_reparse_components(path)
    try:
        resolved = path.resolve(strict=True)
    except OSError as exc:
        raise TrustedArtifactError("artifact path is unavailable") from exc
    if resolved != path.absolute():
        raise TrustedArtifactError("artifact path alias is not supported")
    return resolved


def _reject_reparse_components(path: Path) -> None:
    existing: list[Path] = []
    cursor = path
    while True:
        existing.append(cursor)
        if cursor.parent == cursor:
            break
        cursor = cursor.parent

    for component in reversed(existing):
        try:
            details = component.lstat()
        except FileNotFoundError:
            if component == path:
                raise TrustedArtifactError("artifact file does not exist")
            continue
        attributes = getattr(details, "st_file_attributes", 0)
        reparse_attribute = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
        if stat.S_ISLNK(details.st_mode) or attributes & reparse_attribute:
            raise TrustedArtifactError("artifact path contains a reparse point")


def _read_bounded_regular_file(path: Path) -> bytes:
    try:
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise TrustedArtifactError("artifact is not a regular file")
            if before.st_size <= 0 or before.st_size > MAX_ARTIFACT_BYTES:
                raise TrustedArtifactError("artifact size is invalid")
            payload = stream.read(MAX_ARTIFACT_BYTES + 1)
            after = os.fstat(stream.fileno())
    except OSError as exc:
        raise TrustedArtifactError("artifact cannot be read") from exc

    if len(payload) != before.st_size or len(payload) > MAX_ARTIFACT_BYTES:
        raise TrustedArtifactError("artifact changed or exceeded the size limit")
    identity_before = (
        before.st_dev,
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )
    identity_after = (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mtime_ns,
    )
    if identity_before != identity_after:
        raise TrustedArtifactError("artifact changed while being read")
    return payload


def _validate_artifact(artifact: Any) -> tuple[DecisionTreeClassifier, DecisionTreeClassifier]:
    root = _exact_mapping(artifact, _EXPECTED_TOP_LEVEL_KEYS, "artifact")
    _require_equal(root, "artifact_type", EXPECTED_ARTIFACT_TYPE)
    _require_equal(root, "format_version", EXPECTED_FORMAT_VERSION)
    _require_equal(root, "artifact_version", EXPECTED_ARTIFACT_VERSION)
    _validate_created_at(root.get("created_at_utc"))

    feature_contract = _exact_mapping(
        root.get("feature_contract"), _EXPECTED_FEATURE_KEYS, "feature contract"
    )
    expected_features = list(FEATURE_NAMES)
    if feature_contract.get("feature_names") != expected_features:
        raise TrustedArtifactError("artifact feature contract is incompatible")
    expected_feature_values = {
        "minimum_sample_count": MIN_SAMPLE_COUNT,
        "maximum_window_size": WINDOW_SIZE,
        "window_lengths_used": list(range(MIN_SAMPLE_COUNT, WINDOW_SIZE + 1)),
        "extractor": "ai_trends.extract_features",
        "labeler": "ai_trends.label_sequence_by_rules",
        "trained_labels": list(TRAINED_LABELS),
        "insufficient_data": "rule-based fallback; not a trained class",
        "timestamp_policy": "explicit timezone required; ordered within post-collection group",
        "session_policy": "windows never cross session_id groups",
    }
    for key, expected in expected_feature_values.items():
        _require_equal(feature_contract, key, expected)

    _validate_source(
        _exact_mapping(root.get("source"), _EXPECTED_SOURCE_KEYS, "source metadata")
    )
    _validate_split(
        _exact_mapping(root.get("split"), _EXPECTED_SPLIT_KEYS, "split metadata")
    )
    _validate_versions(_exact_mapping(
        root.get("runtime_versions"),
        _EXPECTED_RUNTIME_VERSION_KEYS,
        "runtime versions",
    ))

    models = _exact_mapping(root.get("models"), frozenset({"bpm", "spo2"}), "models")
    parameters = _exact_mapping(
        root.get("model_parameters"), frozenset({"bpm", "spo2"}), "model parameters"
    )
    validated: list[DecisionTreeClassifier] = []
    for metric in ("bpm", "spo2"):
        model = models[metric]
        _validate_classifier(model)
        if parameters[metric] != model.get_params(deep=False):
            raise TrustedArtifactError("model parameter metadata is inconsistent")
        validated.append(model)

    for key in ("class_distributions", "evaluation"):
        _mapping(root.get(key), key.replace("_", " "))
    if not isinstance(root.get("limitations"), list) or not root["limitations"]:
        raise TrustedArtifactError("artifact limitations are missing")
    return validated[0], validated[1]


def _validate_classifier(model: Any) -> None:
    if type(model) is not DecisionTreeClassifier:
        raise TrustedArtifactError("artifact contains an unsupported model type")
    try:
        check_is_fitted(model)
    except Exception as exc:
        raise TrustedArtifactError("artifact contains an unfitted model") from exc
    if int(model.n_features_in_) != len(FEATURE_NAMES):
        raise TrustedArtifactError("model feature count is incompatible")
    classes = tuple(str(label) for label in model.classes_)
    if len(classes) != len(TRAINED_LABELS) or set(classes) != set(TRAINED_LABELS):
        raise TrustedArtifactError("model class labels are incompatible")


def _validate_source(source: Mapping[str, Any]) -> None:
    expected = {
        "filename": EXPECTED_SOURCE_FILENAME,
        "row_count": EXPECTED_SOURCE_ROWS,
        "group_count": EXPECTED_SOURCE_GROUPS,
        "group_size_minimum": 14,
        "group_size_maximum": 15,
        "timezone": EXPECTED_TIMEZONE,
        "ai_trends_sha256": APPROVED_AI_TRENDS_SHA256,
        "old_serialized_model_loaded": False,
        "synthetic_training_data_used": False,
    }
    for key, value in expected.items():
        _require_equal(source, key, value)
    if not _valid_sha256(source.get("sha256")):
        raise TrustedArtifactError("source CSV provenance hash is invalid")
    required_text = (
        "sensor_origin",
        "session_id_limitation",
        "first_timestamp",
        "last_timestamp",
    )
    if any(not isinstance(source.get(key), str) or not source[key] for key in required_text):
        raise TrustedArtifactError("source provenance metadata is incomplete")


def _validate_split(split: Mapping[str, Any]) -> None:
    _require_equal(split, "split_before_window_creation", True)
    _require_equal(split, "group_overlap_verified_absent", True)
    for key in ("train", "validation", "test"):
        if not isinstance(split.get(key), str) or not split[key]:
            raise TrustedArtifactError("artifact split metadata is incomplete")


def _validate_versions(versions: Mapping[str, Any]) -> None:
    _require_equal(versions, "python", EXPECTED_TRAINING_PYTHON)
    _require_equal(versions, "scikit_learn", EXPECTED_SCIKIT_LEARN)
    _require_equal(versions, "joblib", EXPECTED_JOBLIB)
    artifact_numpy = versions.get("numpy")
    if not isinstance(artifact_numpy, str) or _version_major(artifact_numpy) != 2:
        raise TrustedArtifactError("artifact NumPy version is unsupported")

    if sys.version_info[:2] != (3, 14):
        raise TrustedArtifactError("local Python runtime is unsupported")
    if sklearn.__version__ != EXPECTED_SCIKIT_LEARN:
        raise TrustedArtifactError("local scikit-learn version is incompatible")
    if joblib.__version__ != EXPECTED_JOBLIB:
        raise TrustedArtifactError("local joblib version is incompatible")
    if np.__version__ != "2.5.4":
        raise TrustedArtifactError("local NumPy version is incompatible")


def _validate_created_at(value: Any) -> None:
    if not isinstance(value, str):
        raise TrustedArtifactError("artifact creation timestamp is invalid")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TrustedArtifactError("artifact creation timestamp is invalid") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise TrustedArtifactError("artifact creation timestamp lacks a timezone")


def _mapping(value: Any, description: str) -> Mapping[str, Any]:
    if not isinstance(value, dict):
        raise TrustedArtifactError(f"{description} is invalid")
    return value


def _exact_mapping(
    value: Any, expected_keys: frozenset[str], description: str
) -> Mapping[str, Any]:
    mapping = _mapping(value, description)
    if frozenset(mapping) != expected_keys:
        raise TrustedArtifactError(f"{description} keys are invalid")
    return mapping


def _require_equal(mapping: Mapping[str, Any], key: str, expected: Any) -> None:
    if mapping.get(key) != expected:
        raise TrustedArtifactError(f"artifact {key} is incompatible")


def _valid_sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(_HEX_SHA256.fullmatch(value.lower()))


def _version_major(value: str) -> int | None:
    match = re.match(r"^(\d+)(?:\.|$)", value)
    return int(match.group(1)) if match else None
