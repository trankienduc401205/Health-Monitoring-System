"""Synthetic-data trend classification for the Health Monitor AI demo.

This module deliberately has no Flask, SQLite, device, or network dependency.
It supports either explicit synthetic training or injection of two separately
validated, pretrained ``DecisionTreeClassifier`` instances: one for BPM and
one for SpO2.  The models classify the shape of a recent measurement window;
they do not predict future numeric values, diagnose disease, or raise medical
alarms.

Timestamp handling
------------------
``received_at`` values must be timezone-aware ``datetime`` objects or ISO-8601
strings containing a UTC offset (``Z`` is accepted).  They are converted to
UTC before sorting.  Naive timestamps are rejected instead of guessing a
timezone.  A small future-clock tolerance is allowed, while stale windows use
the rule-based ``INSUFFICIENT_DATA`` fallback.

Session handling
----------------
Every accepted measurement must contain a positive integer ``session_id``.
When no session is requested explicitly, the session containing the newest
valid timestamp is selected.  Samples from different sessions are never
combined.

Synthetic-data limitation
-------------------------
The deterministic training and evaluation generators are intended only to
demonstrate software integration.  Performance on these generated examples is
not evidence of clinical validity or real-world medical performance.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
import random
from typing import Any, Iterable, Mapping, Sequence

from sklearn.tree import DecisionTreeClassifier
from sklearn.utils.validation import check_is_fitted


INCREASING = "INCREASING"
DECREASING = "DECREASING"
STABLE = "STABLE"
FLUCTUATING = "FLUCTUATING"
INSUFFICIENT_DATA = "INSUFFICIENT_DATA"

TRAINED_LABELS = (INCREASING, DECREASING, STABLE, FLUCTUATING)

MIN_SAMPLE_COUNT = 6
WINDOW_SIZE = 10
STALENESS_THRESHOLD = timedelta(minutes=10)
FUTURE_TIMESTAMP_TOLERANCE = timedelta(minutes=2)

MODEL_RANDOM_SEED = 20261103
TRAINING_EXAMPLES_PER_CLASS = 160
EVALUATION_EXAMPLES_PER_CLASS = 40

FEATURE_NAMES = (
    "slope_per_sample",
    "net_change",
    "value_range",
    "standard_deviation",
    "mean_absolute_step",
    "step_standard_deviation",
    "direction_change_ratio",
    "residual_standard_deviation",
)


class ModelNotTrainedError(RuntimeError):
    """Raised when inference is requested before explicit model training."""


@dataclass(frozen=True)
class MetricSpecification:
    """Synthetic ranges and non-medical movement thresholds for one metric."""

    name: str
    minimum_value: float
    maximum_value: float
    baseline_minimum: float
    baseline_maximum: float
    stable_noise: float
    trend_step_minimum: float
    trend_step_maximum: float
    fluctuation_amplitude_minimum: float
    fluctuation_amplitude_maximum: float
    trend_slope_threshold: float
    trend_net_change_threshold: float
    stable_slope_threshold: float
    stable_range_threshold: float
    fluctuation_range_threshold: float
    fluctuation_direction_ratio: float
    training_seed: int
    evaluation_seed: int


BPM_SPECIFICATION = MetricSpecification(
    name="bpm",
    minimum_value=0.0,
    maximum_value=300.0,
    baseline_minimum=65.0,
    baseline_maximum=105.0,
    stable_noise=0.30,
    trend_step_minimum=0.75,
    trend_step_maximum=1.60,
    fluctuation_amplitude_minimum=3.5,
    fluctuation_amplitude_maximum=8.0,
    trend_slope_threshold=0.45,
    trend_net_change_threshold=3.0,
    stable_slope_threshold=0.20,
    stable_range_threshold=2.5,
    fluctuation_range_threshold=4.0,
    fluctuation_direction_ratio=0.50,
    training_seed=41001,
    evaluation_seed=51001,
)

SPO2_SPECIFICATION = MetricSpecification(
    name="spo2",
    minimum_value=0.0,
    maximum_value=100.0,
    baseline_minimum=95.0,
    baseline_maximum=98.0,
    stable_noise=0.08,
    trend_step_minimum=0.18,
    trend_step_maximum=0.38,
    fluctuation_amplitude_minimum=0.70,
    fluctuation_amplitude_maximum=1.60,
    trend_slope_threshold=0.12,
    trend_net_change_threshold=0.80,
    stable_slope_threshold=0.05,
    stable_range_threshold=0.60,
    fluctuation_range_threshold=1.0,
    fluctuation_direction_ratio=0.50,
    training_seed=41002,
    evaluation_seed=51002,
)

METRIC_SPECIFICATIONS = {
    "bpm": BPM_SPECIFICATION,
    "spo2": SPO2_SPECIFICATION,
}


@dataclass(frozen=True)
class _MeasurementCandidate:
    record: Mapping[str, Any]
    timestamp: datetime
    session_id: int
    tie_breaker: tuple[int, int]


def extract_features(values: Sequence[float]) -> list[float]:
    """Extract the feature vector used identically by training and inference."""

    if len(values) < 2:
        raise ValueError("at least two values are required for feature extraction")

    numeric_values = [float(value) for value in values]
    if not all(math.isfinite(value) for value in numeric_values):
        raise ValueError("feature values must be finite")

    count = len(numeric_values)
    x_mean = (count - 1) / 2.0
    y_mean = sum(numeric_values) / count
    denominator = sum((index - x_mean) ** 2 for index in range(count))
    slope = sum(
        (index - x_mean) * (value - y_mean)
        for index, value in enumerate(numeric_values)
    ) / denominator
    intercept = y_mean - slope * x_mean

    residuals = [
        value - (intercept + slope * index)
        for index, value in enumerate(numeric_values)
    ]
    differences = [
        current - previous
        for previous, current in zip(numeric_values, numeric_values[1:])
    ]

    signs = [1 if difference > 0 else -1 if difference < 0 else 0
             for difference in differences]
    nonzero_signs = [sign for sign in signs if sign]
    direction_changes = sum(
        left != right for left, right in zip(nonzero_signs, nonzero_signs[1:])
    )
    direction_change_ratio = (
        direction_changes / (len(nonzero_signs) - 1)
        if len(nonzero_signs) > 1 else 0.0
    )

    def population_standard_deviation(items: Sequence[float]) -> float:
        mean = sum(items) / len(items)
        return math.sqrt(sum((item - mean) ** 2 for item in items) / len(items))

    return [
        slope,
        numeric_values[-1] - numeric_values[0],
        max(numeric_values) - min(numeric_values),
        population_standard_deviation(numeric_values),
        sum(abs(difference) for difference in differences) / len(differences),
        population_standard_deviation(differences),
        direction_change_ratio,
        population_standard_deviation(residuals),
    ]


def label_sequence_by_rules(metric: str, values: Sequence[float]) -> str:
    """Label a synthetic sequence using explicit, non-medical trend rules.

    Rule priority is:

    1. Repeated direction changes plus sufficient range -> ``FLUCTUATING``.
    2. Positive slope and net change -> ``INCREASING``.
    3. Negative slope and net change -> ``DECREASING``.
    4. Low slope and limited range -> ``STABLE``.
    5. Other irregular movement -> ``FLUCTUATING``.

    These thresholds describe movement in generated demonstration data.  They
    are not physiological reference ranges or clinical decision thresholds.
    """

    specification = _metric_specification(metric)
    features = dict(zip(FEATURE_NAMES, extract_features(values)))

    if (
        features["direction_change_ratio"]
        >= specification.fluctuation_direction_ratio
        and features["value_range"]
        >= specification.fluctuation_range_threshold
    ):
        return FLUCTUATING

    if (
        features["slope_per_sample"] >= specification.trend_slope_threshold
        and features["net_change"] >= specification.trend_net_change_threshold
    ):
        return INCREASING

    if (
        features["slope_per_sample"] <= -specification.trend_slope_threshold
        and features["net_change"] <= -specification.trend_net_change_threshold
    ):
        return DECREASING

    if (
        abs(features["slope_per_sample"])
        <= specification.stable_slope_threshold
        and features["value_range"] <= specification.stable_range_threshold
    ):
        return STABLE

    return FLUCTUATING


def generate_synthetic_training_examples(
    metric: str,
) -> list[tuple[list[float], str]]:
    """Return the deterministic training partition for one metric."""

    specification = _metric_specification(metric)
    return _generate_synthetic_examples(
        specification,
        specification.training_seed,
        TRAINING_EXAMPLES_PER_CLASS,
    )


def generate_synthetic_evaluation_examples(
    metric: str,
) -> list[tuple[list[float], str]]:
    """Return a separate deterministic synthetic evaluation partition.

    This partition is never used by :meth:`TrendAnalyzer.train`.  Any accuracy
    measured on it describes only synthetic demonstration behavior.
    """

    specification = _metric_specification(metric)
    return _generate_synthetic_examples(
        specification,
        specification.evaluation_seed,
        EVALUATION_EXAMPLES_PER_CLASS,
    )


class TrendAnalyzer:
    """Own and run independent BPM and SpO2 Decision Tree classifiers."""

    def __init__(self) -> None:
        self.bpm_classifier = DecisionTreeClassifier(
            random_state=MODEL_RANDOM_SEED,
            max_depth=6,
            min_samples_leaf=4,
            class_weight="balanced",
        )
        self.spo2_classifier = DecisionTreeClassifier(
            random_state=MODEL_RANDOM_SEED + 1,
            max_depth=6,
            min_samples_leaf=4,
            class_weight="balanced",
        )
        self._trained = False

    @property
    def is_trained(self) -> bool:
        return self._trained

    @classmethod
    def from_pretrained(
        cls,
        bpm_classifier: DecisionTreeClassifier,
        spo2_classifier: DecisionTreeClassifier,
    ) -> "TrendAnalyzer":
        """Build an analyzer from two already-fitted, validated classifiers.

        Artifact provenance and metadata are validated by the trusted artifact
        loader.  This factory independently enforces the runtime estimator
        contract and never invokes the synthetic training generators.
        """

        classifiers = (bpm_classifier, spo2_classifier)
        for classifier in classifiers:
            if type(classifier) is not DecisionTreeClassifier:
                raise TypeError("pretrained model must be a DecisionTreeClassifier")
            check_is_fitted(classifier)
            if int(classifier.n_features_in_) != len(FEATURE_NAMES):
                raise ValueError("pretrained model has an incompatible feature count")
            classes = tuple(str(label) for label in classifier.classes_)
            if len(classes) != len(TRAINED_LABELS) or set(classes) != set(TRAINED_LABELS):
                raise ValueError("pretrained model has incompatible class labels")

        analyzer = cls()
        analyzer.bpm_classifier = bpm_classifier
        analyzer.spo2_classifier = spo2_classifier
        analyzer._trained = True
        return analyzer

    def train(self) -> "TrendAnalyzer":
        """Explicitly train both models from their separate synthetic sets."""

        bpm_examples = generate_synthetic_training_examples("bpm")
        spo2_examples = generate_synthetic_training_examples("spo2")

        self.bpm_classifier.fit(
            [features for features, _label in bpm_examples],
            [label for _features, label in bpm_examples],
        )
        self.spo2_classifier.fit(
            [features for features, _label in spo2_examples],
            [label for _features, label in spo2_examples],
        )
        self._trained = True
        return self

    def analyze(
        self,
        measurements: Iterable[Mapping[str, Any]],
        *,
        now: datetime | None = None,
        session_id: int | None = None,
    ) -> dict[str, Any]:
        """Classify recent BPM and SpO2 trends from exactly one session."""

        if not self._trained:
            raise ModelNotTrainedError("call train() before analyze()")

        reference_time = _normalize_reference_time(now)
        candidates = _measurement_candidates(measurements, reference_time)

        if session_id is not None:
            if not _valid_session_id(session_id):
                raise ValueError("session_id must be a positive integer")
            selected_session_id = session_id
        elif candidates:
            newest = max(
                candidates,
                key=lambda candidate: (candidate.timestamp, candidate.tie_breaker),
            )
            selected_session_id = newest.session_id
        else:
            selected_session_id = None

        if selected_session_id is None:
            return {
                "session_id": None,
                "bpm": _insufficient_result(0, "no_valid_session"),
                "spo2": _insufficient_result(0, "no_valid_session"),
            }

        session_candidates = [
            candidate for candidate in candidates
            if candidate.session_id == selected_session_id
        ]

        return {
            "session_id": selected_session_id,
            "bpm": self._analyze_metric(
                "bpm", session_candidates, reference_time, self.bpm_classifier
            ),
            "spo2": self._analyze_metric(
                "spo2", session_candidates, reference_time, self.spo2_classifier
            ),
        }

    @staticmethod
    def _analyze_metric(
        metric: str,
        candidates: Sequence[_MeasurementCandidate],
        reference_time: datetime,
        classifier: DecisionTreeClassifier,
    ) -> dict[str, Any]:
        window = _metric_window(metric, candidates)
        sample_count = len(window)

        if sample_count < MIN_SAMPLE_COUNT:
            return _insufficient_result(sample_count, "insufficient_valid_samples")

        newest_timestamp = window[-1][0]
        if reference_time - newest_timestamp > STALENESS_THRESHOLD:
            return _insufficient_result(sample_count, "stale_data")

        values = [value for _timestamp, value in window]
        label = str(classifier.predict([extract_features(values)])[0])
        if label not in TRAINED_LABELS:
            raise RuntimeError("classifier returned an unsupported label")

        return {
            "label": label,
            "sample_count": sample_count,
            "reason": None,
            "window_started_at": window[0][0].isoformat(),
            "window_ended_at": window[-1][0].isoformat(),
        }


def _metric_specification(metric: str) -> MetricSpecification:
    try:
        return METRIC_SPECIFICATIONS[metric]
    except KeyError as exc:
        raise ValueError(f"unsupported metric: {metric}") from exc


def _generate_synthetic_examples(
    specification: MetricSpecification,
    seed: int,
    examples_per_class: int,
) -> list[tuple[list[float], str]]:
    random_generator = random.Random(seed)
    examples: list[tuple[list[float], str]] = []

    for target_label in TRAINED_LABELS:
        accepted = 0
        attempts = 0
        maximum_attempts = examples_per_class * 50

        while accepted < examples_per_class and attempts < maximum_attempts:
            attempts += 1
            length = random_generator.randint(MIN_SAMPLE_COUNT, WINDOW_SIZE)
            sequence = _generate_sequence(
                specification, target_label, length, random_generator
            )
            if label_sequence_by_rules(specification.name, sequence) != target_label:
                continue
            examples.append((extract_features(sequence), target_label))
            accepted += 1

        if accepted != examples_per_class:
            raise RuntimeError(
                f"could not generate enough {target_label} examples for "
                f"{specification.name}"
            )

    random_generator.shuffle(examples)
    return examples


def _generate_sequence(
    specification: MetricSpecification,
    label: str,
    length: int,
    random_generator: random.Random,
) -> list[float]:
    baseline = random_generator.uniform(
        specification.baseline_minimum,
        specification.baseline_maximum,
    )

    if label == STABLE:
        values = [
            baseline + random_generator.uniform(
                -specification.stable_noise,
                specification.stable_noise,
            )
            for _index in range(length)
        ]
    elif label in (INCREASING, DECREASING):
        step = random_generator.uniform(
            specification.trend_step_minimum,
            specification.trend_step_maximum,
        )
        if label == DECREASING:
            step = -step
        midpoint = (length - 1) / 2.0
        values = [
            baseline
            + step * (index - midpoint)
            + random_generator.uniform(
                -specification.stable_noise,
                specification.stable_noise,
            )
            for index in range(length)
        ]
    elif label == FLUCTUATING:
        amplitude = random_generator.uniform(
            specification.fluctuation_amplitude_minimum,
            specification.fluctuation_amplitude_maximum,
        )
        phase = random_generator.choice((-1.0, 1.0))
        values = [
            baseline
            + phase * amplitude * (1.0 if index % 2 == 0 else -1.0)
            + random_generator.uniform(
                -specification.stable_noise,
                specification.stable_noise,
            )
            for index in range(length)
        ]
    else:
        raise ValueError(f"unsupported synthetic label: {label}")

    lower_bound = math.nextafter(specification.minimum_value, math.inf)
    return [
        min(specification.maximum_value, max(lower_bound, value))
        for value in values
    ]


def _normalize_reference_time(value: datetime | None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    normalized = _parse_timestamp(value)
    if normalized is None:
        raise ValueError("now must be timezone-aware")
    return normalized


def _parse_timestamp(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return None
    else:
        return None

    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _valid_session_id(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _measurement_candidates(
    measurements: Iterable[Mapping[str, Any]],
    reference_time: datetime,
) -> list[_MeasurementCandidate]:
    candidates: list[_MeasurementCandidate] = []

    for position, record in enumerate(measurements):
        if not isinstance(record, Mapping):
            continue
        session_id = record.get("session_id")
        timestamp = _parse_timestamp(record.get("received_at"))
        if not _valid_session_id(session_id) or timestamp is None:
            continue
        if timestamp - reference_time > FUTURE_TIMESTAMP_TOLERANCE:
            continue

        measurement_id = record.get("id")
        if isinstance(measurement_id, int) and not isinstance(measurement_id, bool):
            tie_breaker = (1, measurement_id)
        else:
            tie_breaker = (0, position)

        candidates.append(
            _MeasurementCandidate(
                record=record,
                timestamp=timestamp,
                session_id=session_id,
                tie_breaker=tie_breaker,
            )
        )

    return candidates


def _metric_window(
    metric: str,
    candidates: Sequence[_MeasurementCandidate],
) -> list[tuple[datetime, float]]:
    specification = _metric_specification(metric)
    by_timestamp: dict[datetime, tuple[tuple[int, int], float]] = {}

    for candidate in candidates:
        value = candidate.record.get(metric)
        if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(float(value))
        ):
            continue

        numeric_value = float(value)
        if metric == "bpm":
            valid_value = (
                specification.minimum_value
                < numeric_value
                < specification.maximum_value
            )
        else:
            valid_value = (
                specification.minimum_value
                <= numeric_value
                <= specification.maximum_value
            )
        if not valid_value:
            continue

        existing = by_timestamp.get(candidate.timestamp)
        if existing is None or candidate.tie_breaker > existing[0]:
            by_timestamp[candidate.timestamp] = (
                candidate.tie_breaker,
                numeric_value,
            )

    ordered = sorted(
        (timestamp, value_and_tie[1])
        for timestamp, value_and_tie in by_timestamp.items()
    )
    return ordered[-WINDOW_SIZE:]


def _insufficient_result(sample_count: int, reason: str) -> dict[str, Any]:
    return {
        "label": INSUFFICIENT_DATA,
        "sample_count": sample_count,
        "reason": reason,
        "window_started_at": None,
        "window_ended_at": None,
    }

