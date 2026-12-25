"""Flask backend for the ESP32-C3 health-monitoring prototype."""

import hashlib
import hmac
import json
import math
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from functools import wraps
from pathlib import Path
from threading import Lock

import click
from flask import Flask, current_app, jsonify, redirect, render_template, request, session, url_for
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_login import (
    LoginManager,
    UserMixin,
    current_user,
    login_required,
    login_user,
    logout_user,
)
from flask_wtf.csrf import CSRFError, CSRFProtect, generate_csrf
from werkzeug.security import check_password_hash, generate_password_hash

from google_sheets_sync import start_google_sheets_worker

HOST = "0.0.0.0"
PORT = 8000
DB_PATH = Path(__file__).with_name("health_monitor.db")
MEASUREMENT_CHART_RANGES = {
    "1h": (timedelta(hours=1), 15),
    "24h": (timedelta(hours=24), 300),
    "7d": (timedelta(days=7), 1800),
}
AI_TREND_RANGE_RULES = {
    "1h": {
        "delta": timedelta(hours=1),
        "minimum_raw_samples": 6,
        "minimum_span": timedelta(minutes=30),
        "minimum_occupied_periods": 3,
        "coverage_periods": 4,
    },
    "24h": {
        "delta": timedelta(hours=24),
        "minimum_raw_samples": 6,
        "minimum_span": timedelta(hours=12),
        "minimum_occupied_periods": 3,
        "coverage_periods": 4,
    },
    "7d": {
        "delta": timedelta(days=7),
        "minimum_raw_samples": 7,
        "minimum_span": timedelta(days=5),
        "minimum_occupied_periods": 5,
        "coverage_periods": None,
    },
}
AI_TREND_SELECTION_BUCKETS = 10
AI_TREND_MINIMUM_REPRESENTATIVES = 6
AI_TREND_FUTURE_TOLERANCE = timedelta(minutes=2)
VIETNAM_TIMEZONE = timezone(timedelta(hours=7))
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_.-]{3,50}$")
EMAIL_PATTERN = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
COMMON_PASSWORDS = frozenset({
    "12345678", "123456789", "1234567890", "abcdefgh", "abc12345",
    "admin123", "dragon123", "football", "iloveyou", "letmein",
    "matkhau", "matkhau123", "monkey123", "password", "password1",
    "password123", "qwerty123", "qwertyuiop", "welcome", "welcome123",
})
REGISTRATION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32}$")
TELEGRAM_START_PATTERN = re.compile(
    r"^/start(?:@([A-Za-z0-9_]{5,32}))? ([A-Za-z0-9_-]{32,64})$"
)
TELEGRAM_START_COMMAND_PATTERN = re.compile(
    r"^/start(?:@[A-Za-z0-9_]{5,32})?(?:\s|$)"
)
TELEGRAM_BARE_START_PATTERN = re.compile(
    r"^/start(?:@[A-Za-z0-9_]{5,32})?\s*$"
)
TELEGRAM_UPDATE_TYPES = (
    "message",
    "edited_message",
    "channel_post",
    "edited_channel_post",
    "business_connection",
    "business_message",
    "edited_business_message",
    "deleted_business_messages",
    "callback_query",
    "inline_query",
    "chosen_inline_result",
    "shipping_query",
    "pre_checkout_query",
    "poll",
    "poll_answer",
    "my_chat_member",
    "chat_member",
    "chat_join_request",
)

csrf = CSRFProtect()
login_manager = LoginManager()
limiter = Limiter(key_func=get_remote_address, default_limits=[])

_trend_analyzer = None
_trend_analyzer_cache_key = None
_trend_analyzer_lock = Lock()


class TelegramDeliveryFailed(RuntimeError):
    pass


class EmailDeliveryFailed(RuntimeError):
    pass


class User(UserMixin):
    def __init__(self, row):
        self.id = row["id"]
        self.username = row["username"]
        self.role = row["role"]
        self.patient_id = row["patient_id"]
        self._is_active = bool(row["is_active"])

    @property
    def is_active(self):
        return self._is_active


def admin_required(view):
    @wraps(view)
    @login_required
    def protected(*args, **kwargs):
        verified_user_id = session.get("admin_otp_verified_user_id")
        if (
                getattr(current_user, "role", None) != "admin"
                or verified_user_id != int(current_user.id)
        ):
            return jsonify(error="admin_authorization_required"), 403
        return view(*args, **kwargs)

    return protected


def utc_now():
    return datetime.now(timezone.utc)


def strict_measurement_timestamp(value):
    """Parse stored measurement timestamps without guessing a timezone.

    New measurements are stored with ``utc_now().isoformat()`` and therefore
    include an explicit UTC offset. Legacy timezone-naive values are rejected
    for AI analysis because the server cannot safely infer whether they mean
    UTC or Asia/Ho_Chi_Minh.
    """

    if not isinstance(value, str):
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def _valid_ai_metric_value(metric, value):
    if (
            not isinstance(value, (int, float))
            or isinstance(value, bool)
            or not math.isfinite(float(value))
    ):
        return False
    numeric_value = float(value)
    if metric == "bpm":
        return 0 < numeric_value < 300
    return 0 <= numeric_value <= 100


def _ai_metric_candidates(metric, rows, cutoff, analyzed_at):
    by_timestamp = {}
    latest_allowed = analyzed_at + AI_TREND_FUTURE_TOLERANCE
    for position, row in enumerate(rows):
        session_id = row["session_id"]
        timestamp = strict_measurement_timestamp(row["received_at"])
        value = row[metric]
        if (
                not isinstance(session_id, int)
                or isinstance(session_id, bool)
                or session_id <= 0
                or timestamp is None
                or timestamp < cutoff
                or timestamp > latest_allowed
                or not _valid_ai_metric_value(metric, value)
        ):
            continue

        measurement_id = row["id"]
        tie_breaker = (
            (1, measurement_id)
            if isinstance(measurement_id, int) and not isinstance(measurement_id, bool)
            else (0, position)
        )
        existing = by_timestamp.get(timestamp)
        if existing is None or tie_breaker > existing["tie_breaker"]:
            by_timestamp[timestamp] = {
                "id": measurement_id,
                "session_id": session_id,
                "timestamp": timestamp,
                "value": float(value),
                "tie_breaker": tie_breaker,
            }
    return [by_timestamp[timestamp] for timestamp in sorted(by_timestamp)]


def _select_ai_representatives(candidates, cutoff, range_delta):
    bucket_seconds = range_delta.total_seconds() / AI_TREND_SELECTION_BUCKETS
    selected_by_bucket = {}
    for candidate in candidates:
        elapsed_seconds = (candidate["timestamp"] - cutoff).total_seconds()
        bucket_index = int(elapsed_seconds // bucket_seconds)
        bucket_index = min(AI_TREND_SELECTION_BUCKETS - 1, max(0, bucket_index))
        midpoint = cutoff + timedelta(seconds=(bucket_index + 0.5) * bucket_seconds)
        selection_key = (
            abs((candidate["timestamp"] - midpoint).total_seconds()),
            -candidate["timestamp"].timestamp(),
            -candidate["id"],
        )
        existing = selected_by_bucket.get(bucket_index)
        if existing is None or selection_key < existing[0]:
            selected_by_bucket[bucket_index] = (selection_key, candidate)
    return [
        selected_by_bucket[index][1]
        for index in sorted(selected_by_bucket)
    ]


def _ai_occupied_period_count(chart_range, candidates, cutoff, range_delta):
    if chart_range == "7d":
        return len({
            candidate["timestamp"].astimezone(VIETNAM_TIMEZONE).date()
            for candidate in candidates
        })

    period_seconds = range_delta.total_seconds() / 4
    occupied = set()
    for candidate in candidates:
        elapsed_seconds = (candidate["timestamp"] - cutoff).total_seconds()
        period_index = int(elapsed_seconds // period_seconds)
        occupied.add(min(3, max(0, period_index)))
    return len(occupied)


def _range_ai_metric_result(
        metric, rows, analyzer, chart_range, rule, cutoff, analyzed_at
):
    candidates = _ai_metric_candidates(metric, rows, cutoff, analyzed_at)
    representatives = _select_ai_representatives(candidates, cutoff, rule["delta"])
    raw_sample_count = len(candidates)
    representative_count = len(representatives)
    observed_span = (
        candidates[-1]["timestamp"] - candidates[0]["timestamp"]
        if candidates else timedelta(0)
    )
    occupied_periods = _ai_occupied_period_count(
        chart_range, candidates, cutoff, rule["delta"]
    )
    newest_timestamp = candidates[-1]["timestamp"] if candidates else None
    data_age_seconds = (
        max(0, int((analyzed_at - newest_timestamp).total_seconds()))
        if newest_timestamp is not None else None
    )
    session_count = len({candidate["session_id"] for candidate in candidates})

    reason = None
    if raw_sample_count < rule["minimum_raw_samples"]:
        reason = "insufficient_valid_samples"
    elif observed_span < rule["minimum_span"]:
        reason = "insufficient_time_span"
    elif occupied_periods < rule["minimum_occupied_periods"]:
        reason = "insufficient_time_coverage"
    elif representative_count < AI_TREND_MINIMUM_REPRESENTATIVES:
        reason = "insufficient_representatives"

    result = {
        "label": "INSUFFICIENT_DATA",
        "sample_count": representative_count,
        "raw_sample_count": raw_sample_count,
        "representative_count": representative_count,
        "reason": reason,
        "window_started_at": None,
        "window_ended_at": None,
        "newest_measurement_at": (
            newest_timestamp.isoformat() if newest_timestamp is not None else None
        ),
        "data_age_seconds": data_age_seconds,
        "observed_span_seconds": int(observed_span.total_seconds()),
        "occupied_periods": occupied_periods,
        "required_occupied_periods": rule["minimum_occupied_periods"],
        "session_count": session_count,
    }
    if reason is not None:
        return result

    from ai_trends import TRAINED_LABELS, extract_features

    classifier = (
        analyzer.bpm_classifier if metric == "bpm" else analyzer.spo2_classifier
    )
    label = str(classifier.predict([
        extract_features([candidate["value"] for candidate in representatives])
    ])[0])
    if label not in TRAINED_LABELS:
        raise RuntimeError("classifier returned an unsupported label")
    result.update({
        "label": label,
        "reason": None,
        "window_started_at": representatives[0]["timestamp"].isoformat(),
        "window_ended_at": representatives[-1]["timestamp"].isoformat(),
    })
    return result


def get_trend_analyzer():
    """Create and cache the configured AI classifiers once per process."""

    global _trend_analyzer, _trend_analyzer_cache_key
    mode = current_app.config.get("AI_TRENDS_MODE", "synthetic")
    artifact_path = current_app.config.get("AI_TRENDS_ARTIFACT_PATH")
    cache_key = (mode, os.fspath(artifact_path) if artifact_path else None)
    if _trend_analyzer is None or _trend_analyzer_cache_key != cache_key:
        with _trend_analyzer_lock:
            if _trend_analyzer is None or _trend_analyzer_cache_key != cache_key:
                if mode == "synthetic":
                    # Lazy imports keep non-AI commands usable until the
                    # optional scikit-learn runtime dependency is available.
                    from ai_trends import TrendAnalyzer

                    analyzer = TrendAnalyzer().train()
                elif mode == "trusted_artifact":
                    if not artifact_path:
                        raise RuntimeError("AI trusted artifact path is required")
                    from ai_trend_artifact import load_approved_trend_analyzer

                    analyzer = load_approved_trend_analyzer(artifact_path)
                else:
                    raise RuntimeError("unsupported AI trend mode")
                _trend_analyzer = analyzer
                _trend_analyzer_cache_key = cache_key
    return _trend_analyzer


@contextmanager
def open_database(database_path=None):
    path = database_path
    if path is None:
        path = current_app.config["DATABASE"]
    connection = sqlite3.connect(path, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    try:
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def initialize_database(database_path=None):
    path = database_path or DB_PATH
    with open_database(path) as connection:
        # Serialize additive migrations when several Flask workers start together.
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS measurements (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                device_id TEXT NOT NULL,
                bpm REAL NOT NULL,
                spo2 REAL NOT NULL,
                demo INTEGER NOT NULL,
                received_at TEXT NOT NULL
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS patients (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                patient_code TEXT NOT NULL UNIQUE,
                full_name TEXT NOT NULL,
                date_of_birth TEXT,
                sex TEXT,
                phone TEXT,
                account_id INTEGER UNIQUE,
                created_at TEXT NOT NULL
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS measurement_sessions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                patient_id INTEGER NOT NULL REFERENCES patients(id),
                device_id TEXT NOT NULL,
                started_at TEXT NOT NULL,
                ended_at TEXT,
                status TEXT NOT NULL CHECK (status IN ('active', 'completed'))
            )
        """)

        measurement_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(measurements)")
        }
        if "patient_id" not in measurement_columns:
            connection.execute(
                "ALTER TABLE measurements ADD COLUMN patient_id INTEGER REFERENCES patients(id)"
            )
        if "session_id" not in measurement_columns:
            connection.execute(
                "ALTER TABLE measurements ADD COLUMN session_id INTEGER "
                "REFERENCES measurement_sessions(id)"
            )
        if "reference_bpm" not in measurement_columns:
            connection.execute("ALTER TABLE measurements ADD COLUMN reference_bpm REAL")
        if "quality_flag" not in measurement_columns:
            connection.execute("ALTER TABLE measurements ADD COLUMN quality_flag TEXT")
        if "label" not in measurement_columns:
            connection.execute("ALTER TABLE measurements ADD COLUMN label TEXT")

        patient_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(patients)")
        }
        if "account_id" not in patient_columns:
            connection.execute("ALTER TABLE patients ADD COLUMN account_id INTEGER")

        connection.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                email TEXT,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('admin', 'patient')),
                is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                created_at TEXT NOT NULL,
                patient_id INTEGER UNIQUE REFERENCES patients(id),
                CHECK (
                    (role = 'admin' AND patient_id IS NULL) OR
                    (role = 'patient' AND patient_id IS NOT NULL)
                )
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS devices (
                device_id TEXT PRIMARY KEY,
                api_key_hash TEXT NOT NULL CHECK (length(api_key_hash) = 64),
                is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                created_at TEXT NOT NULL,
                owner_user_id INTEGER REFERENCES users(id)
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS pending_registrations (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL UNIQUE COLLATE NOCASE,
                email TEXT,
                verification_channel TEXT NOT NULL DEFAULT 'telegram'
                    CHECK (verification_channel IN ('email', 'telegram')),
                password_hash TEXT NOT NULL,
                link_token_hash TEXT NOT NULL UNIQUE,
                telegram_user_id INTEGER,
                telegram_chat_id INTEGER,
                otp_digest TEXT,
                otp_expires_at TEXT,
                otp_attempt_count INTEGER NOT NULL DEFAULT 0
                    CHECK (otp_attempt_count >= 0),
                resend_available_at TEXT,
                link_token_expires_at TEXT,
                link_token_used_at TEXT,
                telegram_linked_at TEXT,
                browser_session_hash TEXT,
                otp_send_count INTEGER NOT NULL DEFAULT 0
                    CHECK (otp_send_count >= 0),
                otp_used_at TEXT,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'verified', 'expired')),
                created_at TEXT NOT NULL,
                verified_at TEXT,
                consumed_at TEXT
            )
        """)
        pending_columns = {
            row["name"] for row in connection.execute(
                "PRAGMA table_info(pending_registrations)"
            )
        }
        for column in (
            "link_token_expires_at",
            "link_token_used_at",
            "telegram_linked_at",
            "browser_session_hash",
            "otp_used_at",
        ):
            if column not in pending_columns:
                connection.execute(
                    f"ALTER TABLE pending_registrations ADD COLUMN {column} TEXT"
                )
        if "otp_send_count" not in pending_columns:
            connection.execute(
                "ALTER TABLE pending_registrations "
                "ADD COLUMN otp_send_count INTEGER NOT NULL DEFAULT 0"
            )
        if "email" not in pending_columns:
            connection.execute(
                "ALTER TABLE pending_registrations ADD COLUMN email TEXT"
            )
        if "verification_channel" not in pending_columns:
            connection.execute(
                "ALTER TABLE pending_registrations ADD COLUMN verification_channel "
                "TEXT NOT NULL DEFAULT 'telegram' "
                "CHECK (verification_channel IN ('email', 'telegram'))"
            )
        connection.execute("""
            CREATE TABLE IF NOT EXISTS telegram_webhook_updates (
                update_id INTEGER PRIMARY KEY,
                received_at TEXT NOT NULL
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS telegram_accounts (
                user_id INTEGER PRIMARY KEY REFERENCES users(id),
                telegram_user_id INTEGER NOT NULL UNIQUE,
                telegram_chat_id INTEGER NOT NULL,
                telegram_username TEXT,
                verified_at TEXT NOT NULL
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS admin_login_challenges (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL REFERENCES users(id),
                browser_session_hash TEXT NOT NULL,
                otp_digest TEXT NOT NULL,
                otp_expires_at TEXT NOT NULL,
                attempt_count INTEGER NOT NULL DEFAULT 0
                    CHECK (attempt_count >= 0),
                used_at TEXT,
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'verified', 'expired')),
                created_at TEXT NOT NULL
            )
        """)
        device_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(devices)")
        }
        if "owner_user_id" not in device_columns:
            connection.execute(
                "ALTER TABLE devices ADD COLUMN owner_user_id INTEGER REFERENCES users(id)"
            )
        connection.execute("""
            CREATE TABLE IF NOT EXISTS google_sheets_outbox (
                measurement_id INTEGER PRIMARY KEY REFERENCES measurements(id),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'synced')),
                attempt_count INTEGER NOT NULL DEFAULT 0,
                next_attempt_at TEXT NOT NULL,
                last_error TEXT,
                created_at TEXT NOT NULL,
                synced_at TEXT
            )
        """)
        connection.execute("""
            CREATE TABLE IF NOT EXISTS sync_leases (
                name TEXT PRIMARY KEY,
                owner_id TEXT NOT NULL,
                expires_at TEXT NOT NULL
            )
        """)
        user_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(users)")
        }
        if "patient_id" not in user_columns:
            connection.execute(
                "ALTER TABLE users ADD COLUMN patient_id INTEGER REFERENCES patients(id)"
            )
        if "email" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN email TEXT")

        # Legacy releases allowed only one active session in the whole system.
        # Personal devices need one active logical session per device instead.
        connection.execute("DROP INDEX IF EXISTS one_active_measurement_session")
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS one_active_measurement_session_per_device
            ON measurement_sessions(device_id) WHERE status = 'active'
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS measurements_patient_id
            ON measurements(patient_id)
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS measurements_session_id
            ON measurements(session_id)
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS users_patient_id_unique
            ON users(patient_id) WHERE patient_id IS NOT NULL
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS patients_account_id_unique
            ON patients(account_id) WHERE account_id IS NOT NULL
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS google_sheets_outbox_pending
            ON google_sheets_outbox(status, next_attempt_at)
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS devices_owner_user_id_unique
            ON devices(owner_user_id) WHERE owner_user_id IS NOT NULL
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS pending_registrations_expiry
            ON pending_registrations(status, otp_expires_at)
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS pending_telegram_user_unique
            ON pending_registrations(telegram_user_id)
            WHERE telegram_user_id IS NOT NULL
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS pending_telegram_chat_unique
            ON pending_registrations(telegram_chat_id)
            WHERE telegram_chat_id IS NOT NULL
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS telegram_accounts_chat_unique
            ON telegram_accounts(telegram_chat_id)
        """)
        connection.execute("""
            CREATE INDEX IF NOT EXISTS admin_login_challenges_user_status
            ON admin_login_challenges(user_id, status, created_at)
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS users_email_unique
            ON users(email COLLATE NOCASE) WHERE email IS NOT NULL
        """)
        connection.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS pending_email_unique
            ON pending_registrations(email COLLATE NOCASE)
            WHERE email IS NOT NULL AND status = 'pending'
        """)


def read_json_object(max_length=4096):
    length = request.content_length
    if length is None or length <= 0 or length > max_length:
        raise ValueError("invalid content length")
    incoming = request.get_json(silent=True)
    if not isinstance(incoming, dict):
        raise ValueError("JSON object required")
    return incoming


def telegram_update_type(incoming):
    if not isinstance(incoming, dict):
        return "unparsed"
    return next(
        (name for name in TELEGRAM_UPDATE_TYPES if name in incoming),
        "unknown",
    )


def log_telegram_webhook(reason, update_type, status):
    """Log only fixed diagnostic classifications, never Telegram payload values."""
    log_method = (
        current_app.logger.info
        if reason in ("linked", "duplicate_update")
        else current_app.logger.warning
    )
    log_method(
        "telegram_webhook reason=%s update_type=%s status=%s",
        reason,
        update_type,
        status,
    )


def valid_username(username):
    return isinstance(username, str) and USERNAME_PATTERN.fullmatch(username) is not None


def valid_password(password, username):
    if not isinstance(password, str) or not 8 <= len(password) <= 128:
        return False
    normalized = password.casefold()
    stripped = normalized.strip()
    normalized_username = username.casefold()
    if stripped in COMMON_PASSWORDS or len(set(stripped)) <= 1:
        return False
    if stripped in {
        normalized_username,
        f"{normalized_username}123",
        f"{normalized_username}1234",
        f"{normalized_username}@123",
    }:
        return False
    return True


def count_registration_rate_limit(response):
    """Do not charge ordinary payload/field validation failures to registration limits."""
    return response.status_code != 400


def normalize_email(email):
    if not isinstance(email, str):
        return None
    normalized = email.strip().casefold()
    if len(normalized) > 254 or EMAIL_PATTERN.fullmatch(normalized) is None:
        return None
    return normalized


def parse_utc_timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def timestamp_expired(value, lifetime_seconds):
    parsed = parse_utc_timestamp(value)
    return parsed is None or utc_now() >= parsed + timedelta(seconds=lifetime_seconds)


def registration_claim_hash(registration_id, claim):
    return hashlib.sha256(f"{registration_id}:{claim}".encode("utf-8")).hexdigest()


def remember_registration_claim(registration_id, claim):
    claims = dict(session.get("pending_registration_claims", {}))
    claims[registration_id] = claim
    while len(claims) > 5:
        claims.pop(next(iter(claims)))
    session["pending_registration_claims"] = claims


def owns_pending_registration(registration_id, stored_hash):
    claim = session.get("pending_registration_claims", {}).get(registration_id)
    if not isinstance(claim, str) or not isinstance(stored_hash, str):
        return False
    provided_hash = registration_claim_hash(registration_id, claim)
    return hmac.compare_digest(stored_hash, provided_hash)


def otp_digest(registration_id, identity_type, identity_value, otp):
    secret = current_app.config.get("OTP_HMAC_SECRET") or ""
    if not secret:
        return None
    message = f"{registration_id}:{identity_type}:{identity_value}:{otp}"
    return hmac.new(
        secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def telegram_otp_digest(registration_id, telegram_user_id, telegram_chat_id, otp):
    return otp_digest(
        registration_id,
        "telegram",
        f"{telegram_user_id}:{telegram_chat_id}",
        otp,
    )


def send_telegram_message(chat_id, text):
    sender = current_app.config.get("TELEGRAM_MESSAGE_SENDER")
    if sender is not None:
        try:
            sender(chat_id, text)
        except Exception:
            raise TelegramDeliveryFailed() from None
        return
    token = current_app.config.get("TELEGRAM_BOT_TOKEN")
    if not token:
        raise TelegramDeliveryFailed()
    body = json.dumps({"chat_id": chat_id, "text": text}).encode("utf-8")
    try:
        request_object = urllib.request.Request(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(request_object, timeout=5) as response:
            status = getattr(response, "status", None)
            if status is None:
                status = response.getcode()
            response_body = response.read(16_385)
        if not isinstance(status, int) or not 200 <= status < 300:
            raise TelegramDeliveryFailed()
        if len(response_body) > 16_384:
            raise TelegramDeliveryFailed()
        result = json.loads(response_body.decode("utf-8"))
        if not isinstance(result, dict) or result.get("ok") is not True:
            raise TelegramDeliveryFailed()
    except TelegramDeliveryFailed:
        raise
    except Exception:
        raise TelegramDeliveryFailed() from None


def send_email_otp(recipient, otp):
    sender = current_app.config.get("EMAIL_OTP_SENDER")
    if sender is not None:
        try:
            sender(recipient, otp)
        except Exception as exc:
            raise EmailDeliveryFailed() from exc
        return

    host = current_app.config.get("SMTP_HOST")
    from_address = current_app.config.get("SMTP_FROM")
    if not host or not from_address:
        raise EmailDeliveryFailed("SMTP is not configured")
    username = current_app.config.get("SMTP_USERNAME")
    password = current_app.config.get("SMTP_PASSWORD")
    if bool(username) != bool(password):
        raise EmailDeliveryFailed("SMTP authentication is incomplete")

    message = EmailMessage()
    message["Subject"] = "Ma OTP Health Monitor"
    message["From"] = from_address
    message["To"] = recipient
    message.set_content(
        f"Ma OTP Health Monitor cua ban la: {otp}. "
        "Ma co hieu luc trong 5 phut."
    )

    port = int(current_app.config.get("SMTP_PORT", 587))
    timeout = current_app.config.get("SMTP_TIMEOUT_SECONDS", 10)
    use_ssl = current_app.config.get("SMTP_USE_SSL", False)
    use_tls = current_app.config.get("SMTP_USE_TLS", True)
    try:
        if use_ssl:
            with smtplib.SMTP_SSL(
                host, port, timeout=timeout, context=ssl.create_default_context()
            ) as smtp:
                if username:
                    smtp.login(username, password)
                smtp.send_message(message)
        else:
            with smtplib.SMTP(host, port, timeout=timeout) as smtp:
                if use_tls:
                    smtp.starttls(context=ssl.create_default_context())
                if username:
                    smtp.login(username, password)
                smtp.send_message(message)
    except Exception as exc:
        raise EmailDeliveryFailed() from exc


def process_telegram_update(incoming):
    """Process one Telegram update independently of webhook or polling transport."""
    update_type = telegram_update_type(incoming)
    update_id = incoming.get("update_id") if isinstance(incoming, dict) else None
    if not isinstance(update_id, int) or isinstance(update_id, bool):
        log_telegram_webhook("invalid_update_id", update_type, 400)
        return {"error": "invalid_telegram_update"}, 400

    now_text = utc_now().isoformat()
    telegram_chat_id = None
    try:
        with open_database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT 1 FROM telegram_webhook_updates WHERE update_id = ?",
                (update_id,),
            ).fetchone():
                log_telegram_webhook("duplicate_update", update_type, 200)
                return {"status": "duplicate_update"}, 200
            connection.execute("""
                INSERT INTO telegram_webhook_updates (update_id, received_at)
                VALUES (?, ?)
            """, (update_id, now_text))

            message = incoming.get("message")
            if not isinstance(message, dict):
                log_telegram_webhook("unsupported_update", update_type, 200)
                return {"status": "ignored_update"}, 200

            text = message.get("text")
            if not isinstance(text, str):
                log_telegram_webhook("message_without_text", update_type, 200)
                return {"status": "ignored_message"}, 200
            if TELEGRAM_START_COMMAND_PATTERN.match(text) is None:
                log_telegram_webhook("unrelated_message", update_type, 200)
                return {"status": "ignored_message"}, 200

            match = TELEGRAM_START_PATTERN.fullmatch(text)
            if match is None:
                reason = (
                    "start_payload_missing"
                    if TELEGRAM_BARE_START_PATTERN.fullmatch(text)
                    else "start_payload_invalid"
                )
                log_telegram_webhook(reason, update_type, 200)
                return {"status": "ignored_message"}, 200

            addressed_bot, raw_token = match.groups()
            configured_bot = (
                current_app.config.get("TELEGRAM_BOT_USERNAME") or ""
            ).lstrip("@")
            if addressed_bot and addressed_bot.casefold() != configured_bot.casefold():
                log_telegram_webhook("addressed_bot_mismatch", update_type, 200)
                return {"status": "ignored_message"}, 200

            chat = message.get("chat")
            sender = message.get("from")
            if (
                not isinstance(chat, dict)
                or not isinstance(sender, dict)
                or chat.get("type") != "private"
                or not isinstance(chat.get("id"), int)
                or isinstance(chat.get("id"), bool)
                or not isinstance(sender.get("id"), int)
                or isinstance(sender.get("id"), bool)
                or sender.get("is_bot") is True
            ):
                log_telegram_webhook("unsupported_message_context", update_type, 200)
                return {"status": "ignored_message"}, 200

            token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
            telegram_user_id = sender["id"]
            telegram_chat_id = chat["id"]
            pending = connection.execute("""
                SELECT id, status, created_at, link_token_expires_at,
                       link_token_used_at, telegram_user_id, telegram_chat_id,
                       telegram_linked_at
                FROM pending_registrations
                WHERE link_token_hash = ?
            """, (token_hash,)).fetchone()
            link_expires_at = (
                parse_utc_timestamp(pending["link_token_expires_at"])
                if pending is not None
                else None
            )
            if (
                pending is None
                or pending["status"] != "pending"
                or pending["link_token_used_at"] is not None
                or pending["telegram_linked_at"] is not None
                or pending["telegram_user_id"] is not None
                or pending["telegram_chat_id"] is not None
                or timestamp_expired(
                    pending["created_at"],
                    current_app.config["REGISTRATION_TTL_SECONDS"],
                )
                or link_expires_at is None
                or utc_now() >= link_expires_at
            ):
                log_telegram_webhook("link_invalid", update_type, 404)
                return {"error": "telegram_link_invalid"}, 404

            conflict = connection.execute("""
                SELECT 1 FROM pending_registrations
                WHERE id != ? AND (
                    telegram_user_id = ? OR telegram_chat_id = ?
                ) LIMIT 1
            """, (pending["id"], telegram_user_id, telegram_chat_id)).fetchone()
            if conflict is not None:
                log_telegram_webhook("identity_conflict", update_type, 409)
                return {"error": "telegram_identity_already_linked"}, 409

            cursor = connection.execute("""
                UPDATE pending_registrations
                SET telegram_user_id = ?, telegram_chat_id = ?,
                    telegram_linked_at = ?, link_token_used_at = ?
                WHERE id = ? AND status = 'pending'
                  AND link_token_used_at IS NULL
                  AND telegram_linked_at IS NULL
            """, (
                telegram_user_id,
                telegram_chat_id,
                now_text,
                now_text,
                pending["id"],
            ))
            if cursor.rowcount != 1:
                log_telegram_webhook("link_race_lost", update_type, 404)
                return {"error": "telegram_link_invalid"}, 404
    except sqlite3.IntegrityError:
        log_telegram_webhook("identity_conflict", update_type, 409)
        return {"error": "telegram_identity_already_linked"}, 409

    try:
        send_telegram_message(
            telegram_chat_id,
            "Telegram đã được liên kết. Quay lại Health Monitor để tiếp tục.",
        )
    except TelegramDeliveryFailed:
        # Linking remains valid even if the non-secret confirmation cannot be sent.
        pass
    log_telegram_webhook("linked", update_type, 200)
    return {"status": "telegram_linked"}, 200


def retired_admin_api(view):
    """Keep legacy URLs non-operational without retaining role-based access."""
    def disabled(*_args, **_kwargs):
        return jsonify(error="not_found"), 404

    disabled.__name__ = view.__name__
    return disabled


def create_app(test_config=None):
    app = Flask(__name__)
    secret_key = os.environ.get("HEALTH_MONITOR_SECRET_KEY")
    if test_config and test_config.get("SECRET_KEY"):
        secret_key = test_config["SECRET_KEY"]
    if not secret_key:
        raise RuntimeError(
            "Set HEALTH_MONITOR_SECRET_KEY before starting the application."
        )

    app.config.from_mapping(
        SECRET_KEY=secret_key,
        DATABASE=DB_PATH,
        MAX_CONTENT_LENGTH=4096,
        SESSION_COOKIE_NAME="health_monitor_session",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.environ.get("SESSION_COOKIE_SECURE", "0") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
        RATELIMIT_STORAGE_URI=os.environ.get("RATELIMIT_STORAGE_URI", "memory://"),
        RATELIMIT_HEADERS_ENABLED=True,
        WTF_CSRF_TIME_LIMIT=3600,
        GOOGLE_SHEETS_SYNC_ENABLED=bool(
            os.environ.get("GOOGLE_APPLICATION_CREDENTIALS")
            and os.environ.get("GOOGLE_SHEET_ID")
        ),
        GOOGLE_SHEETS_POLL_SECONDS=5,
        TELEGRAM_BOT_TOKEN=os.environ.get("TELEGRAM_BOT_TOKEN"),
        TELEGRAM_BOT_USERNAME=os.environ.get("TELEGRAM_BOT_USERNAME"),
        TELEGRAM_WEBHOOK_SECRET=os.environ.get("TELEGRAM_WEBHOOK_SECRET"),
        TELEGRAM_LINK_TTL_SECONDS=600,
        REGISTRATION_VERIFICATION_CHANNEL=os.environ.get(
            "REGISTRATION_VERIFICATION_CHANNEL", "telegram"
        ),
        REGISTRATION_TTL_SECONDS=86400,
        OTP_HMAC_SECRET=os.environ.get("HEALTH_MONITOR_OTP_SECRET"),
        OTP_TTL_SECONDS=300,
        OTP_RESEND_COOLDOWN_SECONDS=60,
        OTP_MAX_ATTEMPTS=5,
        OTP_MAX_SEND_COUNT=4,
        SMTP_HOST=os.environ.get("HEALTH_MONITOR_SMTP_HOST"),
        SMTP_PORT=int(os.environ.get("HEALTH_MONITOR_SMTP_PORT", "587")),
        SMTP_USERNAME=os.environ.get("HEALTH_MONITOR_SMTP_USERNAME"),
        SMTP_PASSWORD=os.environ.get("HEALTH_MONITOR_SMTP_PASSWORD"),
        SMTP_FROM=os.environ.get("HEALTH_MONITOR_SMTP_FROM"),
        SMTP_USE_TLS=os.environ.get("HEALTH_MONITOR_SMTP_USE_TLS", "1") == "1",
        SMTP_USE_SSL=os.environ.get("HEALTH_MONITOR_SMTP_USE_SSL", "0") == "1",
        SMTP_TIMEOUT_SECONDS=10,
        AI_TRENDS_MODE=os.environ.get("AI_TRENDS_MODE", "synthetic"),
        AI_TRENDS_ARTIFACT_PATH=os.environ.get("AI_TRENDS_ARTIFACT_PATH"),
    )
    if test_config:
        app.config.update(test_config)

    csrf.init_app(app)
    login_manager.init_app(app)
    limiter.init_app(app)
    initialize_database(app.config["DATABASE"])

    @login_manager.user_loader
    def load_user(user_id):
        try:
            numeric_id = int(user_id)
        except (TypeError, ValueError):
            return None
        with open_database() as connection:
            row = connection.execute("""
                SELECT id, username, role, is_active, patient_id
                FROM users WHERE id = ? AND is_active = 1
            """, (numeric_id,)).fetchone()
        return User(row) if row else None

    @login_manager.unauthorized_handler
    def unauthorized():
        return jsonify(error="authentication_required"), 401

    @app.errorhandler(CSRFError)
    def handle_csrf_error(error):
        return jsonify(error="csrf_failed", detail=error.description), 400

    @app.errorhandler(429)
    def handle_rate_limit(error):
        return jsonify(error="too_many_requests"), 429

    @app.after_request
    def security_headers(response):
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Referrer-Policy"] = "no-referrer"
        return response

    @app.get("/")
    @app.get("/login")
    def login_page():
        if current_user.is_authenticated:
            return redirect(url_for("dashboard"))
        return render_template("login.html")

    @app.get("/register")
    def register_page():
        if current_user.is_authenticated:
            return redirect(url_for("dashboard"))
        return render_template("register.html")

    @app.get("/dashboard")
    def dashboard():
        if not current_user.is_authenticated:
            return redirect(url_for("login_page"))
        if current_user.role == "admin":
            if session.get("admin_otp_verified_user_id") != int(current_user.id):
                logout_user()
                session.clear()
                return redirect(url_for("login_page"))
            return redirect(url_for("admin_dashboard"))
        return render_template("patient_dashboard.html")

    @app.get("/admin")
    @admin_required
    def admin_dashboard():
        return render_template("admin_dashboard.html")

    @app.get("/patient")
    def legacy_dashboard_redirect():
        if not current_user.is_authenticated:
            return redirect(url_for("login_page"))
        return redirect(url_for("dashboard"))

    @app.get("/health")
    def health():
        return jsonify(status="running", service="ESP32 HTTP test")

    @app.get("/api/auth/csrf")
    def get_csrf_token():
        return jsonify(csrf_token=generate_csrf())

    @app.post("/api/auth/register")
    @limiter.limit("3 per hour", deduct_when=count_registration_rate_limit)
    @limiter.limit("10 per day", deduct_when=count_registration_rate_limit)
    def register():
        if current_user.is_authenticated:
            return jsonify(error="forbidden"), 403
        try:
            incoming = read_json_object()
            username = incoming["username"]
            password = incoming["password"]
            password_confirmation = incoming["password_confirmation"]
            if not isinstance(username, str):
                raise ValueError("invalid username")
            username = username.strip()
            if not valid_username(username):
                return jsonify(error="invalid_username"), 400
            if not valid_password(password, username):
                return jsonify(error="invalid_password"), 400
            if password_confirmation != password:
                return jsonify(error="passwords_do_not_match"), 400
        except (KeyError, ValueError):
            return jsonify(error="invalid_payload"), 400

        password_hash = generate_password_hash(password, method="scrypt")
        created_at = utc_now().isoformat()
        patient_code = f"USR-{secrets.token_hex(8).upper()}"

        try:
            with open_database() as connection:
                connection.execute("BEGIN IMMEDIATE")
                existing = connection.execute("""
                    SELECT 1 FROM users WHERE username = ? COLLATE NOCASE
                    UNION ALL
                    SELECT 1 FROM pending_registrations
                    WHERE username = ? COLLATE NOCASE
                    LIMIT 1
                """, (username, username)).fetchone()
                if existing is not None:
                    return jsonify(error="username_unavailable"), 409
                patient = connection.execute("""
                    INSERT INTO patients (patient_code, full_name, created_at)
                    VALUES (?, ?, ?)
                """, (patient_code, username, created_at))
                user = connection.execute("""
                    INSERT INTO users (
                        username, email, password_hash, role, is_active,
                        created_at, patient_id
                    ) VALUES (?, NULL, ?, 'patient', 1, ?, ?)
                """, (
                    username,
                    password_hash,
                    created_at,
                    patient.lastrowid,
                ))
                connection.execute(
                    "UPDATE patients SET account_id = ? WHERE id = ?",
                    (user.lastrowid, patient.lastrowid),
                )
        except sqlite3.IntegrityError:
            return jsonify(error="registration_conflict"), 409

        return jsonify(
            status="account_created",
            username=username,
        ), 201

    @app.post("/api/auth/registration/<registration_id>/telegram-link")
    @limiter.limit("5 per hour")
    def create_telegram_link(registration_id):
        if current_app.config["REGISTRATION_VERIFICATION_CHANNEL"] != "telegram":
            return jsonify(error="not_found"), 404
        if REGISTRATION_ID_PATTERN.fullmatch(registration_id) is None:
            return jsonify(error="registration_not_found"), 404
        bot_username = (current_app.config.get("TELEGRAM_BOT_USERNAME") or "").lstrip("@")
        if re.fullmatch(r"[A-Za-z0-9_]{5,32}", bot_username) is None:
            return jsonify(error="telegram_not_configured"), 503

        raw_token = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
        now = utc_now()
        expires_at = (
            now + timedelta(seconds=current_app.config["TELEGRAM_LINK_TTL_SECONDS"])
        ).isoformat()
        with open_database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            pending = connection.execute("""
                SELECT id, status, created_at, verification_channel,
                       telegram_user_id, telegram_chat_id, telegram_linked_at,
                       browser_session_hash
                FROM pending_registrations WHERE id = ?
            """, (registration_id,)).fetchone()
            if pending is None or not owns_pending_registration(
                registration_id, pending["browser_session_hash"]
            ):
                return jsonify(error="registration_not_found"), 404
            if pending["verification_channel"] != "telegram":
                return jsonify(error="registration_not_found"), 404
            if (
                pending["status"] != "pending"
                or timestamp_expired(
                    pending["created_at"],
                    current_app.config["REGISTRATION_TTL_SECONDS"],
                )
            ):
                if pending["status"] == "pending":
                    connection.execute(
                        "UPDATE pending_registrations SET status = 'expired' WHERE id = ?",
                        (registration_id,),
                    )
                return jsonify(error="registration_expired"), 410
            if pending["telegram_linked_at"] is not None:
                return jsonify(status="telegram_linked", linked=True), 200
            connection.execute("""
                UPDATE pending_registrations
                SET link_token_hash = ?, link_token_expires_at = ?,
                    link_token_used_at = NULL
                WHERE id = ? AND status = 'pending'
            """, (token_hash, expires_at, registration_id))

        return jsonify(
            status="telegram_link_ready",
            deep_link=f"https://t.me/{bot_username}?start={raw_token}",
            expires_at=expires_at,
        )

    @app.get("/api/auth/registration/<registration_id>/telegram-status")
    @limiter.limit("60 per minute")
    def telegram_link_status(registration_id):
        if current_app.config["REGISTRATION_VERIFICATION_CHANNEL"] != "telegram":
            return jsonify(error="not_found"), 404
        if REGISTRATION_ID_PATTERN.fullmatch(registration_id) is None:
            return jsonify(error="registration_not_found"), 404
        with open_database() as connection:
            row = connection.execute("""
                SELECT status, created_at, verification_channel,
                       telegram_linked_at, browser_session_hash
                FROM pending_registrations WHERE id = ?
            """, (registration_id,)).fetchone()
            if row is None or not owns_pending_registration(
                registration_id, row["browser_session_hash"]
            ):
                return jsonify(error="registration_not_found"), 404
            if row["verification_channel"] != "telegram":
                return jsonify(error="registration_not_found"), 404
            if (
                row["status"] != "pending"
                or timestamp_expired(
                    row["created_at"],
                    current_app.config["REGISTRATION_TTL_SECONDS"],
                )
            ):
                return jsonify(error="registration_expired"), 410
        linked = row["telegram_linked_at"] is not None
        return jsonify(
            status="telegram_linked" if linked else "pending_telegram_link",
            linked=linked,
        )

    @app.post("/api/auth/registration/<registration_id>/otp/send")
    @limiter.limit("5 per hour")
    def send_registration_otp(registration_id):
        if REGISTRATION_ID_PATTERN.fullmatch(registration_id) is None:
            return jsonify(error="registration_not_found"), 404
        if not current_app.config.get("OTP_HMAC_SECRET"):
            return jsonify(error="otp_not_configured"), 503

        now = utc_now()
        expires_at = (
            now + timedelta(seconds=current_app.config["OTP_TTL_SECONDS"])
        ).isoformat()
        resend_available_at = (
            now + timedelta(seconds=current_app.config["OTP_RESEND_COOLDOWN_SECONDS"])
        ).isoformat()
        otp = f"{secrets.randbelow(1_000_000):06d}"
        try:
            with open_database() as connection:
                connection.execute("BEGIN IMMEDIATE")
                pending = connection.execute("""
                    SELECT id, status, created_at, browser_session_hash,
                           email, verification_channel,
                           telegram_user_id, telegram_chat_id, telegram_linked_at,
                           otp_send_count, resend_available_at
                    FROM pending_registrations WHERE id = ?
                """, (registration_id,)).fetchone()
                if pending is None or not owns_pending_registration(
                    registration_id, pending["browser_session_hash"]
                ):
                    return jsonify(error="registration_not_found"), 404
                if (
                    pending["status"] != "pending"
                    or timestamp_expired(
                        pending["created_at"],
                        current_app.config["REGISTRATION_TTL_SECONDS"],
                    )
                ):
                    return jsonify(error="registration_expired"), 410
                if pending["verification_channel"] == "email":
                    if pending["email"] is None:
                        return jsonify(error="email_not_configured"), 409
                elif (
                    pending["telegram_linked_at"] is None
                    or pending["telegram_user_id"] is None
                    or pending["telegram_chat_id"] is None
                ):
                    return jsonify(error="telegram_not_linked"), 409
                if pending["otp_send_count"] >= current_app.config["OTP_MAX_SEND_COUNT"]:
                    return jsonify(error="otp_send_limit_reached"), 429
                resend_at = parse_utc_timestamp(pending["resend_available_at"])
                if resend_at is not None and now < resend_at:
                    retry_seconds = max(
                        1, int((resend_at - now).total_seconds() + 0.999)
                    )
                    return jsonify(
                        error="otp_resend_cooldown",
                        retry_after_seconds=retry_seconds,
                    ), 429

                if pending["verification_channel"] == "email":
                    digest = otp_digest(
                        registration_id, "email", pending["email"], otp
                    )
                else:
                    digest = telegram_otp_digest(
                        registration_id,
                        pending["telegram_user_id"],
                        pending["telegram_chat_id"],
                        otp,
                    )
                if digest is None:
                    return jsonify(error="otp_not_configured"), 503
                if pending["verification_channel"] == "email":
                    send_email_otp(pending["email"], otp)
                else:
                    send_telegram_message(
                        pending["telegram_chat_id"],
                        f"Mã OTP Health Monitor của bạn là: {otp}. "
                        "Mã có hiệu lực trong 5 phút.",
                    )

                connection.execute("""
                    UPDATE pending_registrations
                    SET otp_digest = ?, otp_expires_at = ?,
                        otp_attempt_count = 0, otp_send_count = otp_send_count + 1,
                        resend_available_at = ?, otp_used_at = NULL
                    WHERE id = ? AND status = 'pending'
                """, (
                    digest,
                    expires_at,
                    resend_available_at,
                    registration_id,
                ))
                sends_remaining = (
                    current_app.config["OTP_MAX_SEND_COUNT"]
                    - pending["otp_send_count"] - 1
                )
        except TelegramDeliveryFailed:
            return jsonify(error="telegram_delivery_failed"), 502
        except EmailDeliveryFailed:
            return jsonify(error="email_delivery_failed"), 502

        return jsonify(
            status="otp_sent",
            expires_at=expires_at,
            resend_available_at=resend_available_at,
            sends_remaining=sends_remaining,
        )

    @app.post("/api/auth/registration/<registration_id>/otp/verify")
    @limiter.limit("20 per minute")
    def verify_registration_otp(registration_id):
        if REGISTRATION_ID_PATTERN.fullmatch(registration_id) is None:
            return jsonify(error="registration_not_found"), 404
        if not current_app.config.get("OTP_HMAC_SECRET"):
            return jsonify(error="otp_not_configured"), 503
        try:
            incoming = read_json_object()
            otp = incoming["otp"]
            if not isinstance(otp, str) or re.fullmatch(r"\d{6}", otp) is None:
                return jsonify(error="invalid_otp_format"), 400
        except (KeyError, ValueError):
            return jsonify(error="invalid_payload"), 400

        now = utc_now()
        try:
            with open_database() as connection:
                connection.execute("BEGIN IMMEDIATE")
                pending = connection.execute("""
                    SELECT id, username, email, verification_channel,
                           password_hash, status, created_at,
                           browser_session_hash, telegram_user_id, telegram_chat_id,
                           telegram_linked_at, otp_digest, otp_expires_at,
                           otp_attempt_count, otp_used_at
                    FROM pending_registrations WHERE id = ?
                """, (registration_id,)).fetchone()
                if pending is None or not owns_pending_registration(
                    registration_id, pending["browser_session_hash"]
                ):
                    return jsonify(error="registration_not_found"), 404
                if pending["status"] != "pending":
                    return jsonify(error="registration_not_pending"), 409
                if timestamp_expired(
                    pending["created_at"],
                    current_app.config["REGISTRATION_TTL_SECONDS"],
                ):
                    connection.execute(
                        "UPDATE pending_registrations SET status = 'expired' WHERE id = ?",
                        (registration_id,),
                    )
                    return jsonify(error="registration_expired"), 410
                if pending["verification_channel"] == "email":
                    if pending["email"] is None:
                        return jsonify(error="email_not_configured"), 409
                elif (
                    pending["telegram_linked_at"] is None
                    or pending["telegram_user_id"] is None
                    or pending["telegram_chat_id"] is None
                ):
                    return jsonify(error="telegram_not_linked"), 409
                if pending["otp_digest"] is None:
                    return jsonify(error="otp_not_sent"), 409
                if pending["otp_used_at"] is not None:
                    return jsonify(error="otp_already_used"), 409
                if pending["otp_attempt_count"] >= current_app.config["OTP_MAX_ATTEMPTS"]:
                    return jsonify(error="otp_locked"), 423
                otp_expires_at = parse_utc_timestamp(pending["otp_expires_at"])
                if otp_expires_at is None or now >= otp_expires_at:
                    return jsonify(error="otp_expired"), 410

                if pending["verification_channel"] == "email":
                    provided_digest = otp_digest(
                        registration_id, "email", pending["email"], otp
                    )
                else:
                    provided_digest = telegram_otp_digest(
                        registration_id,
                        pending["telegram_user_id"],
                        pending["telegram_chat_id"],
                        otp,
                    )
                if not hmac.compare_digest(pending["otp_digest"], provided_digest):
                    attempts = pending["otp_attempt_count"] + 1
                    connection.execute("""
                        UPDATE pending_registrations
                        SET otp_attempt_count = ? WHERE id = ?
                    """, (attempts, registration_id))
                    remaining = max(
                        0, current_app.config["OTP_MAX_ATTEMPTS"] - attempts
                    )
                    if remaining == 0:
                        return jsonify(error="otp_locked", attempts_remaining=0), 423
                    return jsonify(
                        error="invalid_otp", attempts_remaining=remaining
                    ), 400

                if connection.execute(
                    "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE",
                    (pending["username"],),
                ).fetchone():
                    return jsonify(error="registration_conflict"), 409
                if pending["email"] is not None and connection.execute("""
                    SELECT 1 FROM users WHERE email = ? COLLATE NOCASE
                """, (pending["email"],)).fetchone():
                    return jsonify(error="registration_conflict"), 409
                if pending["verification_channel"] == "telegram" and connection.execute("""
                    SELECT 1 FROM telegram_accounts
                    WHERE telegram_user_id = ? OR telegram_chat_id = ?
                    LIMIT 1
                """, (
                    pending["telegram_user_id"],
                    pending["telegram_chat_id"],
                )).fetchone():
                    return jsonify(error="registration_conflict"), 409

                activated_at = now.isoformat()
                patient_code = f"USR-{registration_id[:16]}"
                patient = connection.execute("""
                    INSERT INTO patients (patient_code, full_name, created_at)
                    VALUES (?, ?, ?)
                """, (patient_code, pending["username"], activated_at))
                user = connection.execute("""
                    INSERT INTO users (
                        username, email, password_hash, role, is_active,
                        created_at, patient_id
                    ) VALUES (?, ?, ?, 'patient', 1, ?, ?)
                """, (
                    pending["username"],
                    pending["email"],
                    pending["password_hash"],
                    activated_at,
                    patient.lastrowid,
                ))
                connection.execute(
                    "UPDATE patients SET account_id = ? WHERE id = ?",
                    (user.lastrowid, patient.lastrowid),
                )
                if pending["verification_channel"] == "telegram":
                    connection.execute("""
                        INSERT INTO telegram_accounts (
                            user_id, telegram_user_id, telegram_chat_id,
                            telegram_username, verified_at
                        ) VALUES (?, ?, ?, NULL, ?)
                    """, (
                        user.lastrowid,
                        pending["telegram_user_id"],
                        pending["telegram_chat_id"],
                        activated_at,
                    ))
                connection.execute("""
                    UPDATE pending_registrations
                    SET status = 'verified', consumed_at = ?, otp_used_at = ?,
                        otp_digest = NULL
                    WHERE id = ? AND status = 'pending'
                """, (activated_at, activated_at, registration_id))
        except sqlite3.IntegrityError:
            return jsonify(error="registration_conflict"), 409

        claims = dict(session.get("pending_registration_claims", {}))
        claims.pop(registration_id, None)
        session["pending_registration_claims"] = claims
        return jsonify(
            status="account_activated",
            username=pending["username"],
        ), 201

    @app.post("/api/telegram/webhook")
    @csrf.exempt
    @limiter.limit("120 per minute")
    def telegram_webhook():
        expected_secret = current_app.config.get("TELEGRAM_WEBHOOK_SECRET") or ""
        provided_secret = request.headers.get("X-Telegram-Bot-Api-Secret-Token", "")
        if not expected_secret or not hmac.compare_digest(expected_secret, provided_secret):
            log_telegram_webhook("secret_rejected", "unparsed", 401)
            return jsonify(error="telegram_webhook_unauthorized"), 401
        try:
            incoming = read_json_object(max_length=4096)
        except (TypeError, ValueError):
            log_telegram_webhook("invalid_json", "unparsed", 400)
            return jsonify(error="invalid_telegram_update"), 400
        result, status = process_telegram_update(incoming)
        return jsonify(result), status

    @app.post("/api/auth/login")
    @limiter.limit("5 per minute")
    def login():
        try:
            incoming = read_json_object()
            username = incoming["username"]
            password = incoming["password"]
            if not valid_username(username) or not isinstance(password, str):
                raise ValueError("invalid credentials")
        except (KeyError, ValueError) as exc:
            return jsonify(error="invalid_payload", detail=str(exc)), 400

        with open_database() as connection:
            row = connection.execute("""
                SELECT id, username, password_hash, role, is_active, patient_id
                FROM users WHERE username = ? COLLATE NOCASE
            """, (username,)).fetchone()

        if row is None or not bool(row["is_active"]) or not check_password_hash(
                row["password_hash"], password):
            return jsonify(error="invalid_credentials"), 401

        if row["role"] == "admin":
            if not current_app.config.get("OTP_HMAC_SECRET"):
                return jsonify(error="otp_not_configured"), 503
            with open_database() as connection:
                telegram = connection.execute("""
                    SELECT telegram_user_id, telegram_chat_id
                    FROM telegram_accounts WHERE user_id = ?
                """, (row["id"],)).fetchone()
            if telegram is None:
                return jsonify(error="admin_telegram_not_configured"), 409

            challenge_id = secrets.token_urlsafe(24)
            browser_claim = secrets.token_urlsafe(32)
            browser_session_hash = registration_claim_hash(
                challenge_id, browser_claim
            )
            otp = f"{secrets.randbelow(1_000_000):06d}"
            digest = otp_digest(
                challenge_id,
                "admin_login",
                f"{telegram['telegram_user_id']}:{telegram['telegram_chat_id']}",
                otp,
            )
            now = utc_now()
            expires_at = (
                now + timedelta(seconds=current_app.config["OTP_TTL_SECONDS"])
            ).isoformat()
            try:
                with open_database() as connection:
                    connection.execute("BEGIN IMMEDIATE")
                    connection.execute("""
                        UPDATE admin_login_challenges
                        SET status = 'expired'
                        WHERE user_id = ? AND status = 'pending'
                    """, (row["id"],))
                    connection.execute("""
                        INSERT INTO admin_login_challenges (
                            id, user_id, browser_session_hash, otp_digest,
                            otp_expires_at, status, created_at
                        ) VALUES (?, ?, ?, ?, ?, 'pending', ?)
                    """, (
                        challenge_id,
                        row["id"],
                        browser_session_hash,
                        digest,
                        expires_at,
                        now.isoformat(),
                    ))
                    send_telegram_message(
                        telegram["telegram_chat_id"],
                        "Ma OTP dang nhap ADMIN Vital Signs Monitor cua ban la: "
                        f"{otp}. Ma co hieu luc trong 5 phut.",
                    )
            except TelegramDeliveryFailed:
                return jsonify(error="telegram_delivery_failed"), 502

            session.clear()
            session.permanent = True
            session["admin_login_challenge_id"] = challenge_id
            session["admin_login_claim"] = browser_claim
            return jsonify(
                status="admin_otp_required",
                expires_at=expires_at,
            ), 202

        session.clear()
        session.permanent = True
        login_user(User(row), remember=False, fresh=True)
        return jsonify(
            status="logged_in",
            user={
                "id": row["id"],
                "username": row["username"],
                "role": row["role"],
                "patient_id": row["patient_id"],
            },
        )

    @app.post("/api/auth/admin-otp/verify")
    @limiter.limit("10 per minute")
    def verify_admin_login_otp():
        challenge_id = session.get("admin_login_challenge_id")
        browser_claim = session.get("admin_login_claim")
        if not isinstance(challenge_id, str) or not isinstance(browser_claim, str):
            return jsonify(error="admin_login_challenge_not_found"), 400
        try:
            incoming = read_json_object()
            otp = incoming["otp"]
            if not isinstance(otp, str) or re.fullmatch(r"\d{6}", otp) is None:
                return jsonify(error="invalid_otp_format"), 400
        except (KeyError, ValueError):
            return jsonify(error="invalid_payload"), 400

        now = utc_now()
        with open_database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            challenge = connection.execute("""
                SELECT c.id AS challenge_id, c.user_id,
                       c.browser_session_hash, c.otp_digest,
                       c.otp_expires_at, c.attempt_count, c.used_at, c.status,
                       u.id AS id, u.username, u.role, u.is_active, u.patient_id,
                       t.telegram_user_id, t.telegram_chat_id
                FROM admin_login_challenges AS c
                JOIN users AS u ON u.id = c.user_id
                JOIN telegram_accounts AS t ON t.user_id = u.id
                WHERE c.id = ?
            """, (challenge_id,)).fetchone()
            claim_hash = registration_claim_hash(challenge_id, browser_claim)
            if challenge is None or not hmac.compare_digest(
                    challenge["browser_session_hash"], claim_hash
            ):
                return jsonify(error="admin_login_challenge_not_found"), 400
            if (
                    challenge["role"] != "admin"
                    or not bool(challenge["is_active"])
                    or challenge["status"] != "pending"
                    or challenge["used_at"] is not None
            ):
                return jsonify(error="admin_otp_already_used"), 409
            expires_at = parse_utc_timestamp(challenge["otp_expires_at"])
            if expires_at is None or now >= expires_at:
                connection.execute("""
                    UPDATE admin_login_challenges SET status = 'expired'
                    WHERE id = ? AND status = 'pending'
                """, (challenge_id,))
                return jsonify(error="admin_otp_expired"), 410
            if challenge["attempt_count"] >= current_app.config["OTP_MAX_ATTEMPTS"]:
                return jsonify(error="admin_otp_locked"), 423

            provided_digest = otp_digest(
                challenge_id,
                "admin_login",
                f"{challenge['telegram_user_id']}:{challenge['telegram_chat_id']}",
                otp,
            )
            if not hmac.compare_digest(challenge["otp_digest"], provided_digest):
                attempts = challenge["attempt_count"] + 1
                connection.execute("""
                    UPDATE admin_login_challenges SET attempt_count = ?
                    WHERE id = ? AND status = 'pending'
                """, (attempts, challenge_id))
                remaining = max(
                    0, current_app.config["OTP_MAX_ATTEMPTS"] - attempts
                )
                if remaining == 0:
                    return jsonify(
                        error="admin_otp_locked", attempts_remaining=0
                    ), 423
                return jsonify(
                    error="invalid_otp", attempts_remaining=remaining
                ), 400

            used_at = now.isoformat()
            connection.execute("""
                UPDATE admin_login_challenges
                SET status = 'verified', used_at = ?
                WHERE id = ? AND status = 'pending' AND used_at IS NULL
            """, (used_at, challenge_id))

        session.clear()
        session.permanent = True
        login_user(User(challenge), remember=False, fresh=True)
        session["admin_otp_verified_user_id"] = challenge["user_id"]
        return jsonify(
            status="logged_in",
            user={
                "id": challenge["user_id"],
                "username": challenge["username"],
                "role": "admin",
                "patient_id": None,
            },
        )

    @app.post("/api/auth/logout")
    @login_required
    def logout():
        logout_user()
        session.clear()
        return jsonify(status="logged_out")

    @app.get("/api/auth/session")
    def auth_session():
        if not current_user.is_authenticated:
            return jsonify(authenticated=False)
        return jsonify(
            authenticated=True,
            user={
                "id": current_user.id,
                "username": current_user.username,
                "role": current_user.role,
                "patient_id": current_user.patient_id,
            },
        )

    @app.get("/api/user/profile")
    @login_required
    def user_profile():
        if current_user.patient_id is None:
            return jsonify(error="health_profile_unavailable"), 409
        with open_database() as connection:
            row = connection.execute("""
                SELECT id, patient_code, full_name, date_of_birth, sex, phone
                FROM patients WHERE id = ?
            """, (current_user.patient_id,)).fetchone()
        if row is None:
            return jsonify(error="patient_not_found"), 404
        return jsonify(dict(row))

    def monitoring_snapshot(patient_id):
        with open_database() as connection:
            latest = connection.execute("""
                SELECT id, device_id, bpm, spo2, demo, received_at, session_id
                FROM measurements
                WHERE patient_id = ?
                ORDER BY id DESC LIMIT 1
            """, (patient_id,)).fetchone()
            active = connection.execute("""
                SELECT id, device_id, started_at
                FROM measurement_sessions
                WHERE patient_id = ? AND status = 'active'
                LIMIT 1
            """, (patient_id,)).fetchone()
        latest_data = dict(latest) if latest else None
        if latest_data:
            latest_data["demo"] = bool(latest_data["demo"])
        return {
            "patient_id": patient_id,
            "active_session": dict(active) if active else None,
            "latest": latest_data,
        }

    @app.get("/api/user/monitoring")
    @login_required
    def user_monitoring():
        if current_user.patient_id is None:
            return jsonify(error="health_profile_unavailable"), 409
        return jsonify(monitoring_snapshot(current_user.patient_id))

    @app.get("/api/user/ai-trends")
    @login_required
    def user_ai_trends():
        if current_user.patient_id is None:
            return jsonify(error="health_profile_unavailable"), 409

        analyzed_at = utc_now()
        chart_range = request.args.get("range", "").strip()
        if chart_range:
            rule = AI_TREND_RANGE_RULES.get(chart_range)
            if rule is None:
                return jsonify(error="invalid_measurement_range"), 400

            cutoff = analyzed_at - rule["delta"]
            latest_allowed = analyzed_at + AI_TREND_FUTURE_TOLERANCE
            with open_database() as connection:
                rows = connection.execute("""
                    SELECT m.id, m.session_id, m.bpm, m.spo2, m.received_at
                    FROM measurements AS m
                    JOIN measurement_sessions AS s
                      ON s.id = m.session_id
                     AND s.patient_id = m.patient_id
                     AND s.device_id = m.device_id
                    WHERE m.patient_id = ?
                      AND julianday(m.received_at) >= julianday(?)
                      AND julianday(m.received_at) <= julianday(?)
                    ORDER BY julianday(m.received_at), m.id
                """, (
                    current_user.patient_id,
                    cutoff.isoformat(),
                    latest_allowed.isoformat(),
                )).fetchall()

            try:
                analyzer = get_trend_analyzer()
            except (ImportError, RuntimeError):
                return jsonify(error="ai_unavailable"), 503

            result = {
                metric: _range_ai_metric_result(
                    metric,
                    rows,
                    analyzer,
                    chart_range,
                    rule,
                    cutoff,
                    analyzed_at,
                )
                for metric in ("bpm", "spo2")
            }
            return jsonify({
                "status": "analyzed",
                "analyzed_at": analyzed_at.isoformat(),
                "range": chart_range,
                "range_started_at": cutoff.isoformat(),
                "range_ended_at": analyzed_at.isoformat(),
                "session_id": None,
                "bpm": result["bpm"],
                "spo2": result["spo2"],
            })

        with open_database() as connection:
            latest_session = connection.execute("""
                SELECT session_id
                FROM measurements
                WHERE patient_id = ? AND session_id IS NOT NULL
                ORDER BY id DESC
                LIMIT 1
            """, (current_user.patient_id,)).fetchone()

            rows = []
            if latest_session is not None:
                rows = connection.execute("""
                    SELECT id, session_id, bpm, spo2, received_at
                    FROM measurements
                    WHERE patient_id = ? AND session_id = ?
                    ORDER BY id DESC
                    LIMIT 100
                """, (
                    current_user.patient_id,
                    latest_session["session_id"],
                )).fetchall()

        measurements = []
        for row in rows:
            timestamp = strict_measurement_timestamp(row["received_at"])
            if timestamp is None:
                continue
            measurement = dict(row)
            measurement["received_at"] = timestamp
            measurements.append(measurement)

        try:
            analyzer = get_trend_analyzer()
        except (ImportError, RuntimeError):
            return jsonify(error="ai_unavailable"), 503

        session_id = latest_session["session_id"] if latest_session else None
        result = analyzer.analyze(
            measurements,
            now=analyzed_at,
            session_id=session_id,
        )
        return jsonify(
            status="analyzed",
            analyzed_at=analyzed_at.isoformat(),
            session_id=result["session_id"],
            bpm=result["bpm"],
            spo2=result["spo2"],
        )

    @app.get("/api/measurements")
    @login_required
    def get_measurements():
        chart_range = request.args.get("range", "").strip()
        if chart_range:
            range_configuration = MEASUREMENT_CHART_RANGES.get(chart_range)
            if range_configuration is None:
                return jsonify(error="invalid_measurement_range"), 400
            if current_user.patient_id is None:
                return jsonify(error="health_profile_unavailable"), 409
            range_delta, bucket_seconds = range_configuration
            cutoff = (utc_now() - range_delta).isoformat()
            maximum_points = int(range_delta.total_seconds() // bucket_seconds) + 1
            with open_database() as connection:
                rows = connection.execute("""
                    WITH ranged AS (
                        SELECT id, device_id, bpm, spo2, demo, received_at,
                               ROW_NUMBER() OVER (
                                   PARTITION BY CAST(
                                       ((julianday(received_at) - julianday(?)) * 86400)
                                       / ? AS INTEGER
                                   )
                                   ORDER BY julianday(received_at) DESC, id DESC
                               ) AS bucket_rank
                        FROM measurements
                        WHERE patient_id = ?
                          AND julianday(received_at) >= julianday(?)
                    )
                    SELECT id, device_id, bpm, spo2, demo, received_at
                    FROM ranged
                    WHERE bucket_rank = 1
                    ORDER BY julianday(received_at) DESC, id DESC
                    LIMIT ?
                """, (
                    cutoff,
                    bucket_seconds,
                    current_user.patient_id,
                    cutoff,
                    maximum_points,
                )).fetchall()
            measurements = [dict(row) for row in rows]
            for measurement in measurements:
                measurement["demo"] = bool(measurement["demo"])
            return jsonify(measurements)

        try:
            limit = int(request.args.get("limit", "20"))
            if not 1 <= limit <= 100:
                raise ValueError("limit must be between 1 and 100")
        except ValueError as exc:
            return jsonify(error="invalid_limit", detail=str(exc)), 400

        if current_user.patient_id is None:
            return jsonify(error="health_profile_unavailable"), 409

        with open_database() as connection:
            rows = connection.execute("""
                SELECT id, device_id, bpm, spo2, demo, received_at
                FROM measurements
                WHERE patient_id = ?
                ORDER BY id DESC LIMIT ?
            """, (current_user.patient_id, limit)).fetchall()

        measurements = [dict(row) for row in rows]
        for measurement in measurements:
            measurement["demo"] = bool(measurement["demo"])
        return jsonify(measurements)

    def authenticate_device(connection, device_id):
        authorization = request.headers.get("Authorization", "")
        scheme, separator, api_key = authorization.partition(" ")
        if not separator or scheme.lower() != "bearer" or not api_key.strip():
            response = jsonify(error="device_authentication_required")
            response.status_code = 401
            response.headers["WWW-Authenticate"] = "Bearer"
            return response

        provided_hash = hashlib.sha256(api_key.strip().encode("utf-8")).hexdigest()
        device = connection.execute("""
            SELECT api_key_hash, is_active
            FROM devices WHERE device_id = ?
        """, (device_id,)).fetchone()
        expected_hash = device["api_key_hash"] if device else "0" * 64
        key_matches = hmac.compare_digest(expected_hash, provided_hash)
        if device is None or not key_matches or not bool(device["is_active"]):
            return jsonify(error="device_authentication_failed"), 403
        return None

    def device_owner_context(connection, device_id):
        owner = connection.execute("""
            SELECT d.owner_user_id, u.patient_id, u.is_active
            FROM devices AS d
            LEFT JOIN users AS u ON u.id = d.owner_user_id
            WHERE d.device_id = ?
        """, (device_id,)).fetchone()
        if owner is None or owner["owner_user_id"] is None:
            return None, None
        if (
                owner["patient_id"] is None
                or not bool(owner["is_active"])
        ):
            return None, (jsonify(error="device_owner_unavailable"), 409)
        return owner, None

    @app.get("/api/device/measurement-session")
    def get_device_measurement_session():
        device_id = request.args.get("device_id", "").strip()
        if not device_id or len(device_id) > 100:
            return jsonify(error="invalid_device_id"), 400

        with open_database() as connection:
            authentication_error = authenticate_device(connection, device_id)
            if authentication_error is not None:
                return authentication_error

            owner, owner_error = device_owner_context(connection, device_id)
            if owner_error is not None:
                return owner_error

            # Never infer ownership from legacy sessions. Unowned devices keep
            # using the existing Admin-managed session flow.
            if owner is None:
                active_session = connection.execute("""
                    SELECT id, device_id, started_at
                    FROM measurement_sessions
                    WHERE device_id = ? AND status = 'active'
                    LIMIT 1
                """, (device_id,)).fetchone()
            else:
                # Serialize concurrent firmware polls before checking/creating
                # the single active logical session for this device.
                connection.execute("BEGIN IMMEDIATE")
                owner, owner_error = device_owner_context(connection, device_id)
                if owner_error is not None:
                    return owner_error
                if owner is None:
                    return jsonify(error="device_owner_unavailable"), 409
                active_session = connection.execute("""
                    SELECT id, patient_id, device_id, started_at
                    FROM measurement_sessions
                    WHERE device_id = ? AND status = 'active'
                    LIMIT 1
                """, (device_id,)).fetchone()
                if active_session is not None:
                    if active_session["patient_id"] != owner["patient_id"]:
                        return jsonify(error="device_owner_session_conflict"), 409
                else:
                    started_at = utc_now().isoformat()
                    cursor = connection.execute("""
                        INSERT INTO measurement_sessions (
                            patient_id, device_id, started_at, status
                        ) VALUES (?, ?, ?, 'active')
                    """, (owner["patient_id"], device_id, started_at))
                    active_session = {
                        "id": cursor.lastrowid,
                        "patient_id": owner["patient_id"],
                        "device_id": device_id,
                        "started_at": started_at,
                    }

        if active_session is None:
            return jsonify(error="no_active_measurement_session"), 409
        return jsonify(
            session_id=active_session["id"],
            device_id=active_session["device_id"],
            started_at=active_session["started_at"],
            status="active",
        )

    @app.post("/api/measurements")
    @csrf.exempt
    def receive_measurement():
        try:
            incoming = read_json_object(max_length=2048)
            device_id = incoming["device_id"]
            bpm = incoming["bpm"]
            spo2 = incoming["spo2"]
            demo = incoming["demo"]
            session_id = incoming["session_id"]
            if not isinstance(device_id, str) or not device_id.strip() or len(device_id) > 100:
                raise ValueError("invalid device_id")
            if not isinstance(bpm, (int, float)) or isinstance(bpm, bool):
                raise ValueError("invalid bpm")
            if not isinstance(spo2, (int, float)) or isinstance(spo2, bool):
                raise ValueError("invalid spo2")
            if not isinstance(demo, bool):
                raise ValueError("invalid demo")
            if not isinstance(session_id, int) or isinstance(session_id, bool) or session_id <= 0:
                raise ValueError("invalid session_id")
            if not 0 < bpm < 300 or not 0 <= spo2 <= 100:
                raise ValueError("values out of accepted test bounds")
        except (KeyError, ValueError) as exc:
            return jsonify(error="invalid_payload", detail=str(exc)), 400

        received_at = utc_now().isoformat()
        with open_database() as connection:
            authentication_error = authenticate_device(connection, device_id.strip())
            if authentication_error is not None:
                return authentication_error

            connection.execute("BEGIN IMMEDIATE")
            owner, owner_error = device_owner_context(connection, device_id.strip())
            if owner_error is not None:
                return owner_error
            active_session = connection.execute("""
                SELECT id, patient_id, device_id
                FROM measurement_sessions
                WHERE id = ? AND device_id = ? AND status = 'active'
            """, (session_id, device_id.strip())).fetchone()
            if active_session is None:
                return jsonify(error="measurement_session_mismatch"), 409
            if owner is not None and active_session["patient_id"] != owner["patient_id"]:
                return jsonify(error="device_owner_session_conflict"), 409
            cursor = connection.execute("""
                INSERT INTO measurements (
                    device_id, bpm, spo2, demo, received_at, patient_id, session_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (
                device_id.strip(), bpm, spo2, int(demo), received_at,
                active_session["patient_id"], active_session["id"],
            ))
            measurement_id = cursor.lastrowid
            if not demo:
                connection.execute("""
                    INSERT INTO google_sheets_outbox (
                        measurement_id, status, attempt_count, next_attempt_at,
                        created_at
                    ) VALUES (?, 'pending', 0, ?, ?)
                """, (measurement_id, received_at, received_at))

        print(
            f"Received: BPM={bpm}, SpO2={spo2}, from={request.remote_addr}",
            flush=True,
        )
        return jsonify(
            status="received",
            message="HTTP POST test succeeded",
            classification={"status": "not_implemented", "label": None},
            received_at=received_at,
        )

    @app.get("/api/admin/users")
    @admin_required
    def get_admin_users():
        with open_database() as connection:
            rows = connection.execute("""
                SELECT u.id, u.username, u.is_active, u.created_at,
                       p.id AS patient_id, p.patient_code, p.full_name,
                       COUNT(m.id) AS measurement_count
                FROM users AS u
                JOIN patients AS p ON p.id = u.patient_id
                LEFT JOIN measurements AS m ON m.patient_id = p.id
                WHERE u.role = 'patient'
                GROUP BY u.id, u.username, u.is_active, u.created_at,
                         p.id, p.patient_code, p.full_name
                ORDER BY u.id ASC
            """).fetchall()
        users = [dict(row) for row in rows]
        for user in users:
            user["is_active"] = bool(user["is_active"])
        return jsonify(users=users)

    @app.get("/api/admin/measurements")
    @admin_required
    def get_admin_measurements():
        try:
            page = int(request.args.get("page", "1"))
            limit = int(request.args.get("limit", "50"))
            if page < 1 or not 1 <= limit <= 100:
                raise ValueError("invalid pagination")
            user_id_text = request.args.get("user_id", "").strip()
            user_id = int(user_id_text) if user_id_text else None
            if user_id is not None and user_id <= 0:
                raise ValueError("invalid user_id")
            start_text = request.args.get("from", "").strip()
            end_text = request.args.get("to", "").strip()
            start = strict_measurement_timestamp(start_text) if start_text else None
            end = strict_measurement_timestamp(end_text) if end_text else None
            if start_text and start is None:
                raise ValueError("invalid from timestamp")
            if end_text and end is None:
                raise ValueError("invalid to timestamp")
            if start and end and start > end:
                raise ValueError("invalid time range")
        except (TypeError, ValueError) as exc:
            return jsonify(error="invalid_filter", detail=str(exc)), 400

        conditions = ["u.role = 'patient'"]
        parameters = []
        if user_id is not None:
            conditions.append("u.id = ?")
            parameters.append(user_id)
        if start is not None:
            conditions.append("m.received_at >= ?")
            parameters.append(start.astimezone(timezone.utc).isoformat())
        if end is not None:
            conditions.append("m.received_at <= ?")
            parameters.append(end.astimezone(timezone.utc).isoformat())
        where_clause = " AND ".join(conditions)
        offset = (page - 1) * limit

        with open_database() as connection:
            total = connection.execute(f"""
                SELECT COUNT(*)
                FROM measurements AS m
                JOIN patients AS p ON p.id = m.patient_id
                JOIN users AS u ON u.patient_id = p.id
                WHERE {where_clause}
            """, parameters).fetchone()[0]
            rows = connection.execute(f"""
                SELECT m.id, m.bpm, m.spo2, m.demo, m.received_at,
                       m.session_id, u.id AS user_id, u.username,
                       p.id AS patient_id, p.patient_code,
                       s.started_at AS session_started_at,
                       s.ended_at AS session_ended_at,
                       s.status AS session_status
                FROM measurements AS m
                JOIN patients AS p ON p.id = m.patient_id
                JOIN users AS u ON u.patient_id = p.id
                LEFT JOIN measurement_sessions AS s ON s.id = m.session_id
                WHERE {where_clause}
                ORDER BY m.received_at DESC, m.id DESC
                LIMIT ? OFFSET ?
            """, [*parameters, limit, offset]).fetchall()

        measurements = [dict(row) for row in rows]
        for measurement in measurements:
            measurement["demo"] = bool(measurement["demo"])
        return jsonify(
            measurements=measurements,
            pagination={
                "page": page,
                "limit": limit,
                "total": total,
                "pages": (total + limit - 1) // limit,
            },
        )

    @app.get("/api/admin/patients")
    @retired_admin_api
    def get_patients():
        with open_database() as connection:
            rows = connection.execute("""
                SELECT id, patient_code, full_name, date_of_birth, sex, phone,
                       account_id, created_at
                FROM patients ORDER BY id DESC
            """).fetchall()
        return jsonify([dict(row) for row in rows])

    @app.get("/api/admin/patients/<int:patient_id>/measurements")
    @retired_admin_api
    def get_patient_measurements(patient_id):
        try:
            limit = int(request.args.get("limit", "100"))
            if not 1 <= limit <= 500:
                raise ValueError("limit must be between 1 and 500")
        except ValueError as exc:
            return jsonify(error="invalid_limit", detail=str(exc)), 400

        with open_database() as connection:
            patient = connection.execute("""
                SELECT id, patient_code, full_name
                FROM patients WHERE id = ?
            """, (patient_id,)).fetchone()
            if patient is None:
                return jsonify(error="patient_not_found"), 404
            rows = connection.execute("""
                SELECT id, device_id, bpm, spo2, demo, received_at, session_id
                FROM measurements
                WHERE patient_id = ?
                ORDER BY id DESC LIMIT ?
            """, (patient_id, limit)).fetchall()

        measurements = [dict(row) for row in rows]
        for measurement in measurements:
            measurement["demo"] = bool(measurement["demo"])
        return jsonify(patient=dict(patient), measurements=measurements)

    @app.get("/api/admin/patients/<int:patient_id>/monitoring")
    @retired_admin_api
    def get_patient_monitoring(patient_id):
        with open_database() as connection:
            patient_exists = connection.execute(
                "SELECT 1 FROM patients WHERE id = ?", (patient_id,)
            ).fetchone()
        if patient_exists is None:
            return jsonify(error="patient_not_found"), 404
        return jsonify(monitoring_snapshot(patient_id))

    @app.post("/api/admin/patients")
    @retired_admin_api
    def create_patient():
        try:
            incoming = read_json_object()
            patient_code = incoming["patient_code"]
            full_name = incoming["full_name"]
            date_of_birth = incoming.get("date_of_birth")
            sex = incoming.get("sex")
            phone = incoming.get("phone")
            if not isinstance(patient_code, str) or not patient_code.strip() or len(patient_code) > 50:
                raise ValueError("invalid patient_code")
            if not isinstance(full_name, str) or not full_name.strip() or len(full_name) > 200:
                raise ValueError("invalid full_name")
            if date_of_birth is not None:
                if not isinstance(date_of_birth, str):
                    raise ValueError("invalid date_of_birth")
                date.fromisoformat(date_of_birth)
            if sex is not None and (not isinstance(sex, str) or len(sex) > 30):
                raise ValueError("invalid sex")
            if phone is not None and (not isinstance(phone, str) or len(phone) > 50):
                raise ValueError("invalid phone")
        except (KeyError, ValueError) as exc:
            return jsonify(error="invalid_payload", detail=str(exc)), 400

        created_at = utc_now().isoformat()
        try:
            with open_database() as connection:
                cursor = connection.execute("""
                    INSERT INTO patients (
                        patient_code, full_name, date_of_birth, sex, phone, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                """, (
                    patient_code.strip(), full_name.strip(), date_of_birth,
                    sex.strip() if sex else None,
                    phone.strip() if phone else None,
                    created_at,
                ))
                patient_id = cursor.lastrowid
        except sqlite3.IntegrityError:
            return jsonify(error="patient_code_already_exists"), 409

        return jsonify(
            id=patient_id,
            patient_code=patient_code.strip(),
            full_name=full_name.strip(),
            date_of_birth=date_of_birth,
            sex=sex.strip() if sex else None,
            phone=phone.strip() if phone else None,
            account_id=None,
            created_at=created_at,
        ), 201

    @app.post("/api/admin/users")
    @retired_admin_api
    def create_patient_user():
        try:
            incoming = read_json_object()
            username = incoming["username"]
            password = incoming["password"]
            patient_id = incoming["patient_id"]
            if not valid_username(username):
                raise ValueError("invalid username")
            if not isinstance(password, str) or not 12 <= len(password) <= 256:
                raise ValueError("password must contain 12 to 256 characters")
            if not isinstance(patient_id, int) or isinstance(patient_id, bool) or patient_id <= 0:
                raise ValueError("invalid patient_id")
        except (KeyError, ValueError) as exc:
            return jsonify(error="invalid_payload", detail=str(exc)), 400

        created_at = utc_now().isoformat()
        password_hash = generate_password_hash(password, method="scrypt")
        try:
            with open_database() as connection:
                connection.execute("BEGIN IMMEDIATE")
                patient = connection.execute(
                    "SELECT id, account_id FROM patients WHERE id = ?", (patient_id,)
                ).fetchone()
                if patient is None:
                    return jsonify(error="patient_not_found"), 404
                if patient["account_id"] is not None:
                    return jsonify(error="patient_already_has_account"), 409
                cursor = connection.execute("""
                    INSERT INTO users (
                        username, password_hash, role, is_active, created_at, patient_id
                    ) VALUES (?, ?, 'patient', 1, ?, ?)
                """, (username, password_hash, created_at, patient_id))
                user_id = cursor.lastrowid
                connection.execute(
                    "UPDATE patients SET account_id = ? WHERE id = ?",
                    (user_id, patient_id),
                )
        except sqlite3.IntegrityError:
            return jsonify(error="username_or_patient_already_linked"), 409

        return jsonify(
            id=user_id,
            username=username,
            role="patient",
            is_active=True,
            patient_id=patient_id,
            created_at=created_at,
        ), 201

    @app.get("/api/admin/measurement-sessions/active")
    @retired_admin_api
    def get_active_measurement_session():
        with open_database() as connection:
            row = connection.execute("""
                SELECT s.id, s.patient_id, p.patient_code, p.full_name,
                       s.device_id, s.started_at, s.ended_at, s.status
                FROM measurement_sessions AS s
                JOIN patients AS p ON p.id = s.patient_id
                WHERE s.status = 'active'
            """).fetchone()
        return jsonify(dict(row) if row else None)

    @app.post("/api/admin/measurement-sessions/start")
    @retired_admin_api
    def start_measurement_session():
        try:
            incoming = read_json_object()
            patient_id = incoming["patient_id"]
            device_id = incoming["device_id"]
            if not isinstance(patient_id, int) or isinstance(patient_id, bool) or patient_id <= 0:
                raise ValueError("invalid patient_id")
            if not isinstance(device_id, str) or not device_id.strip() or len(device_id) > 100:
                raise ValueError("invalid device_id")
        except (KeyError, ValueError) as exc:
            return jsonify(error="invalid_payload", detail=str(exc)), 400

        now = utc_now()
        started_at = now.isoformat()
        with open_database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            patient = connection.execute(
                "SELECT id FROM patients WHERE id = ?", (patient_id,)
            ).fetchone()
            if patient is None:
                return jsonify(error="patient_not_found"), 404
            active = connection.execute(
                "SELECT id FROM measurement_sessions WHERE status = 'active'"
            ).fetchone()
            if active is not None:
                return jsonify(
                    error="measurement_session_already_active",
                    session_id=active["id"],
                ), 409

            previous = connection.execute("""
                SELECT ended_at FROM measurement_sessions
                WHERE device_id = ? AND status = 'completed' AND ended_at IS NOT NULL
                ORDER BY id DESC LIMIT 1
            """, (device_id.strip(),)).fetchone()
            if previous is not None:
                elapsed = (now - datetime.fromisoformat(previous["ended_at"])).total_seconds()
                if elapsed < SESSION_SWITCH_GUARD_SECONDS:
                    return jsonify(
                        error="session_switch_guard_active",
                        retry_after_seconds=ceil(SESSION_SWITCH_GUARD_SECONDS - elapsed),
                    ), 409

            cursor = connection.execute("""
                INSERT INTO measurement_sessions (
                    patient_id, device_id, started_at, status
                ) VALUES (?, ?, ?, 'active')
            """, (patient_id, device_id.strip(), started_at))
            measurement_session_id = cursor.lastrowid

        return jsonify(
            id=measurement_session_id,
            patient_id=patient_id,
            device_id=device_id.strip(),
            started_at=started_at,
            ended_at=None,
            status="active",
        ), 201

    @app.post("/api/admin/measurement-sessions/<int:session_id>/end")
    @retired_admin_api
    def end_measurement_session(session_id):
        ended_at = utc_now().isoformat()
        with open_database() as connection:
            connection.execute("BEGIN IMMEDIATE")
            cursor = connection.execute("""
                UPDATE measurement_sessions
                SET status = 'completed', ended_at = ?
                WHERE id = ? AND status = 'active'
            """, (ended_at, session_id))
            if cursor.rowcount == 0:
                return jsonify(error="active_measurement_session_not_found"), 404
        return jsonify(id=session_id, ended_at=ended_at, status="completed")

    @app.cli.command("link-device-owner")
    @click.option("--device-id", required=True)
    @click.option("--username", required=True)
    def link_device_owner(device_id, username):
        """Link one registered device to one active patient account."""
        device_id = device_id.strip()
        username = username.strip()
        if not device_id or len(device_id) > 100:
            raise click.ClickException("Invalid device ID.")
        if not valid_username(username):
            raise click.ClickException("Invalid username.")

        try:
            with open_database() as connection:
                connection.execute("BEGIN IMMEDIATE")
                device = connection.execute("""
                    SELECT device_id, owner_user_id
                    FROM devices WHERE device_id = ?
                """, (device_id,)).fetchone()
                if device is None:
                    raise click.ClickException("Device not found.")

                owner = connection.execute("""
                    SELECT id, patient_id, is_active
                    FROM users WHERE username = ? COLLATE NOCASE
                """, (username,)).fetchone()
                if (
                        owner is None
                        or owner["patient_id"] is None
                        or not bool(owner["is_active"])
                ):
                    raise click.ClickException("Active user account not found.")

                if device["owner_user_id"] is not None:
                    if device["owner_user_id"] == owner["id"]:
                        click.echo("Device is already linked to this account.")
                        return
                    raise click.ClickException("Device is already linked to another account.")

                conflicting_session = connection.execute("""
                    SELECT id FROM measurement_sessions
                    WHERE device_id = ? AND status = 'active' AND patient_id != ?
                    LIMIT 1
                """, (device_id, owner["patient_id"])).fetchone()
                if conflicting_session is not None:
                    raise click.ClickException(
                        "End the conflicting legacy session before linking this device."
                    )

                connection.execute(
                    "UPDATE devices SET owner_user_id = ? WHERE device_id = ?",
                    (owner["id"], device_id),
                )
        except sqlite3.IntegrityError as exc:
            raise click.ClickException(
                "This account is already linked to another device."
            ) from exc

        click.echo("Device ownership linked.")

    if app.config["GOOGLE_SHEETS_SYNC_ENABLED"]:
        sheet_id = os.environ.get("GOOGLE_SHEET_ID")
        if not sheet_id:
            raise RuntimeError("Set GOOGLE_SHEET_ID when Google Sheets sync is enabled.")
        start_google_sheets_worker(
            app.config["DATABASE"],
            sheet_id,
            poll_seconds=app.config["GOOGLE_SHEETS_POLL_SECONDS"],
        )

    return app


if __name__ == "__main__":
    create_app().run(host=HOST, port=PORT, threaded=True)
