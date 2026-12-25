"""Fail-closed staging launcher for real Email OTP end-to-end testing."""

import argparse
import json
import os
import re
import sqlite3
from pathlib import Path

from server import DB_PATH, create_app, open_database, utc_now


STAGING_ENVIRONMENT = "staging"
STAGING_DATABASE_ENV = "HEALTH_MONITOR_STAGING_DATABASE"
REQUIRED_TELEGRAM_SETTINGS = (
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_BOT_USERNAME",
    "TELEGRAM_WEBHOOK_SECRET",
    "HEALTH_MONITOR_OTP_SECRET",
)
REQUIRED_EMAIL_SETTINGS = (
    "HEALTH_MONITOR_SMTP_HOST",
    "HEALTH_MONITOR_SMTP_PORT",
    "HEALTH_MONITOR_SMTP_USERNAME",
    "HEALTH_MONITOR_SMTP_PASSWORD",
    "HEALTH_MONITOR_SMTP_FROM",
    "HEALTH_MONITOR_OTP_SECRET",
)
REQUIRED_TABLES = {
    "devices",
    "google_sheets_outbox",
    "measurement_sessions",
    "measurements",
    "patients",
    "pending_registrations",
    "sync_leases",
    "telegram_accounts",
    "telegram_webhook_updates",
    "users",
}
REQUIRED_PENDING_COLUMNS = {
    "browser_session_hash",
    "consumed_at",
    "email",
    "link_token_expires_at",
    "link_token_hash",
    "link_token_used_at",
    "otp_attempt_count",
    "otp_digest",
    "otp_expires_at",
    "otp_send_count",
    "otp_used_at",
    "resend_available_at",
    "telegram_chat_id",
    "telegram_linked_at",
    "telegram_user_id",
    "verification_channel",
}
REQUIRED_INDEXES = {
    "devices_owner_user_id_unique",
    "one_active_measurement_session_per_device",
    "pending_telegram_chat_unique",
    "pending_telegram_user_unique",
    "telegram_accounts_chat_unique",
    "users_email_unique",
    "pending_email_unique",
}


def staging_database_path(environ=None):
    environ = environ or os.environ
    raw_path = environ.get(STAGING_DATABASE_ENV, "").strip()
    if not raw_path:
        raise RuntimeError(f"Set {STAGING_DATABASE_ENV} to an explicit absolute path")
    path = Path(raw_path)
    if not path.is_absolute():
        raise RuntimeError(f"{STAGING_DATABASE_ENV} must be an absolute path")
    path = path.resolve()
    if path == DB_PATH.resolve() or path.name.casefold() == DB_PATH.name.casefold():
        raise RuntimeError("Refusing to use the production database name or path")
    return path


def assert_existing_database_is_staging(path):
    path = Path(path).resolve()
    if not path.exists():
        return False
    uri = path.as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        marker_table = connection.execute("""
            SELECT 1 FROM sqlite_master
            WHERE type='table' AND name='environment_metadata'
        """).fetchone()
        if marker_table is None:
            raise RuntimeError(
                "Existing database is not marked as staging; refusing to open it"
            )
        marker = connection.execute("""
            SELECT value FROM environment_metadata WHERE key='environment'
        """).fetchone()
        if marker is None or marker[0] != STAGING_ENVIRONMENT:
            raise RuntimeError("Existing database has an invalid staging marker")
    finally:
        connection.close()
    return True


def mark_new_staging_database(path):
    connection = sqlite3.connect(Path(path).resolve(), timeout=5)
    try:
        connection.execute("""
            CREATE TABLE environment_metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
        """)
        connection.executemany(
            "INSERT INTO environment_metadata (key, value) VALUES (?, ?)",
            (
                ("environment", STAGING_ENVIRONMENT),
                ("created_at", utc_now().isoformat()),
            ),
        )
        connection.commit()
    finally:
        connection.close()


def telegram_configuration_errors(environ=None):
    environ = environ or os.environ
    missing = [name for name in REQUIRED_TELEGRAM_SETTINGS if not environ.get(name)]
    errors = [f"Missing {name}" for name in missing]
    bot_username = (environ.get("TELEGRAM_BOT_USERNAME") or "").lstrip("@")
    if bot_username and re.fullmatch(r"[A-Za-z0-9_]{5,32}", bot_username) is None:
        errors.append("TELEGRAM_BOT_USERNAME has an invalid format")
    flask_secret = environ.get("HEALTH_MONITOR_SECRET_KEY", "")
    otp_secret = environ.get("HEALTH_MONITOR_OTP_SECRET", "")
    webhook_secret = environ.get("TELEGRAM_WEBHOOK_SECRET", "")
    for name, value in (
        ("HEALTH_MONITOR_SECRET_KEY", flask_secret),
        ("HEALTH_MONITOR_OTP_SECRET", otp_secret),
        ("TELEGRAM_WEBHOOK_SECRET", webhook_secret),
    ):
        if value and len(value) < 32:
            errors.append(f"{name} must contain at least 32 characters")
    nonempty_secrets = [value for value in (flask_secret, otp_secret, webhook_secret) if value]
    if len(nonempty_secrets) != len(set(nonempty_secrets)):
        errors.append("Flask, OTP and webhook secrets must be different")
    return errors


def email_configuration_errors(environ=None):
    environ = environ or os.environ
    missing = [name for name in REQUIRED_EMAIL_SETTINGS if not environ.get(name)]
    errors = [f"Missing {name}" for name in missing]
    try:
        port = int(environ.get("HEALTH_MONITOR_SMTP_PORT", "0"))
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        errors.append("HEALTH_MONITOR_SMTP_PORT must be between 1 and 65535")
    flask_secret = environ.get("HEALTH_MONITOR_SECRET_KEY", "")
    otp_secret = environ.get("HEALTH_MONITOR_OTP_SECRET", "")
    if flask_secret and len(flask_secret) < 32:
        errors.append("HEALTH_MONITOR_SECRET_KEY must contain at least 32 characters")
    if otp_secret and len(otp_secret) < 32:
        errors.append("HEALTH_MONITOR_OTP_SECRET must contain at least 32 characters")
    if flask_secret and otp_secret and flask_secret == otp_secret:
        errors.append("Flask and OTP secrets must be different")
    return errors


def validate_staging_database(path):
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    try:
        tables = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        pending_columns = {
            row["name"]
            for row in connection.execute("PRAGMA table_info(pending_registrations)")
        }
        indexes = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        marker = connection.execute("""
            SELECT value FROM environment_metadata WHERE key='environment'
        """).fetchone()
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_key_violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        device_count = connection.execute("SELECT COUNT(*) FROM devices").fetchone()[0]
        return {
            "environment": marker["value"] if marker else None,
            "integrity_check": integrity,
            "foreign_key_violations": len(foreign_key_violations),
            "required_tables_present": REQUIRED_TABLES.issubset(tables),
            "required_pending_columns_present": REQUIRED_PENDING_COLUMNS.issubset(
                pending_columns
            ),
            "required_indexes_present": REQUIRED_INDEXES.issubset(indexes),
            "device_count": device_count,
        }
    finally:
        connection.close()


def create_staging_app(environ=None, require_telegram=False, test_config=None):
    environ = environ or os.environ
    database = staging_database_path(environ)
    database.parent.mkdir(parents=True, exist_ok=True)
    database_existed = assert_existing_database_is_staging(database)

    flask_secret = environ.get("HEALTH_MONITOR_SECRET_KEY")
    if not flask_secret:
        raise RuntimeError("Set HEALTH_MONITOR_SECRET_KEY for staging")
    telegram_errors = telegram_configuration_errors(environ)
    if require_telegram and telegram_errors:
        raise RuntimeError(
            "Invalid Telegram staging configuration: "
            + "; ".join(telegram_errors)
        )

    config = {
        "SECRET_KEY": flask_secret,
        "DATABASE": database,
        "GOOGLE_SHEETS_SYNC_ENABLED": False,
        "TELEGRAM_BOT_TOKEN": environ.get("TELEGRAM_BOT_TOKEN"),
        "TELEGRAM_BOT_USERNAME": environ.get("TELEGRAM_BOT_USERNAME"),
        "TELEGRAM_WEBHOOK_SECRET": environ.get("TELEGRAM_WEBHOOK_SECRET"),
        "OTP_HMAC_SECRET": environ.get("HEALTH_MONITOR_OTP_SECRET"),
        "REGISTRATION_VERIFICATION_CHANNEL": "telegram",
        "SMTP_HOST": environ.get("HEALTH_MONITOR_SMTP_HOST"),
        "SMTP_PORT": int(environ.get("HEALTH_MONITOR_SMTP_PORT", "587")),
        "SMTP_USERNAME": environ.get("HEALTH_MONITOR_SMTP_USERNAME"),
        "SMTP_PASSWORD": environ.get("HEALTH_MONITOR_SMTP_PASSWORD"),
        "SMTP_FROM": environ.get("HEALTH_MONITOR_SMTP_FROM"),
        "SMTP_USE_TLS": environ.get("HEALTH_MONITOR_SMTP_USE_TLS", "1") == "1",
        "SMTP_USE_SSL": environ.get("HEALTH_MONITOR_SMTP_USE_SSL", "0") == "1",
        "SESSION_COOKIE_SECURE": environ.get("SESSION_COOKIE_SECURE", "1") == "1",
        "STAGING_MODE": True,
    }
    if test_config:
        config.update(test_config)
    app = create_app(config)

    if not database_existed:
        with app.app_context(), open_database() as connection:
            if connection.execute("SELECT COUNT(*) FROM devices").fetchone()[0] != 0:
                raise RuntimeError("New staging database unexpectedly contains devices")
        mark_new_staging_database(database)

    report = validate_staging_database(database)
    schema_ok = all((
        report["environment"] == STAGING_ENVIRONMENT,
        report["integrity_check"] == "ok",
        report["foreign_key_violations"] == 0,
        report["required_tables_present"],
        report["required_pending_columns_present"],
        report["required_indexes_present"],
    ))
    if not schema_ok:
        raise RuntimeError("Staging database schema validation failed")
    app.config["STAGING_PREFLIGHT"] = report
    app.config["STAGING_TELEGRAM_ERRORS"] = telegram_errors
    return app


def parse_arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--run", action="store_true")
    return parser.parse_args()


def main():
    args = parse_arguments()
    app = create_staging_app(require_telegram=args.run)
    report = {
        "staging_ready": not app.config["STAGING_TELEGRAM_ERRORS"],
        "database": str(Path(app.config["DATABASE"]).resolve()),
        "google_sheets_sync_enabled": app.config["GOOGLE_SHEETS_SYNC_ENABLED"],
        "schema": app.config["STAGING_PREFLIGHT"],
        "telegram_configuration_errors": app.config["STAGING_TELEGRAM_ERRORS"],
    }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    if args.run:
        host = os.environ.get("HEALTH_MONITOR_STAGING_HOST", "127.0.0.1")
        port = int(os.environ.get("HEALTH_MONITOR_STAGING_PORT", "8001"))
        app.run(host=host, port=port, threaded=True, debug=False, use_reloader=False)


if __name__ == "__main__":
    main()
