"""Run an isolated localhost registration demo with explicit Telegram polling."""

from __future__ import annotations

import os
import secrets
import socket
import tempfile
import threading
from pathlib import Path


DEMO_HOST = "127.0.0.1"
DEMO_PORT = 8013
DEMO_DATABASE_NAME = "telegram_registration_demo.db"
EXPECTED_TEMP_ROOT = Path(r"C:\Users\ASUS\AppData\Local\Temp")
PROJECT_ROOT = Path(__file__).resolve().parent
PROTECTED_DATABASE_PATHS = (
    Path(r"D:\DA CHUYEN NGANH\esp32-http-test\esp32-http-test\health_monitor.db"),
    Path(r"D:\HealthMonitor-Staging\health_monitor_staging.db"),
)


def normalized_path(path):
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def path_has_reparse_point(path):
    stat_result = os.lstat(path)
    attributes = getattr(stat_result, "st_file_attributes", 0)
    reparse_attribute = getattr(os, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_attribute)


def validate_existing_path_components(path):
    current = Path(path.anchor)
    if not current.exists() or path_has_reparse_point(current):
        raise RuntimeError("TELEGRAM_DEMO_PATH_INVALID")
    for part in path.parts[1:]:
        current = current / part
        if not current.exists():
            break
        if path_has_reparse_point(current):
            raise RuntimeError("TELEGRAM_DEMO_REPARSE_POINT_REJECTED")


def ensure_port_available():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        probe.bind((DEMO_HOST, DEMO_PORT))


def disabled_email_sender(*_args, **_kwargs):
    raise RuntimeError("EMAIL_DISABLED_IN_TELEGRAM_DEMO")


def run_demo():
    bot_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    bot_username = (os.environ.get("TELEGRAM_BOT_USERNAME") or "").lstrip("@")
    if not bot_token or not bot_username:
        raise RuntimeError("SET_TELEGRAM_BOT_TOKEN_AND_USERNAME")

    # Remove inherited application configuration before importing the app. The
    # two explicitly captured Telegram values are passed through test_config.
    for name in tuple(os.environ):
        upper_name = name.upper()
        if upper_name.startswith((
            "HEALTH_MONITOR_",
            "TELEGRAM_",
            "GOOGLE_",
            "SMTP_",
            "EMAIL_",
            "FLASK_",
        )) or upper_name in {
            "DATABASE",
            "DATABASE_URL",
            "DB_PATH",
            "RATELIMIT_STORAGE_URI",
            "SESSION_COOKIE_SECURE",
        }:
            del os.environ[name]

    import server
    from telegram_polling import (
        TelegramPollingError,
        run_telegram_polling,
    )

    if normalized_path(Path(server.__file__)) != normalized_path(PROJECT_ROOT / "server.py"):
        raise RuntimeError("UNEXPECTED_SERVER_MODULE")
    if not EXPECTED_TEMP_ROOT.is_dir():
        raise RuntimeError("APPROVED_TEMP_ROOT_MISSING")
    validate_existing_path_components(EXPECTED_TEMP_ROOT)
    ensure_port_available()

    with tempfile.TemporaryDirectory(
        prefix="health-monitor-telegram-demo-",
        dir=EXPECTED_TEMP_ROOT,
    ) as temporary_directory:
        workspace = Path(temporary_directory)
        database = workspace / DEMO_DATABASE_NAME
        validate_existing_path_components(workspace)
        if path_has_reparse_point(workspace):
            raise RuntimeError("TELEGRAM_DEMO_WORKSPACE_REPARSE_POINT_REJECTED")
        workspace_name = normalized_path(workspace)
        database_name = normalized_path(database)
        if os.path.commonpath((database_name, workspace_name)) != workspace_name:
            raise RuntimeError("TELEGRAM_DEMO_DATABASE_OUTSIDE_WORKSPACE")
        if any(
            database_name == normalized_path(protected)
            for protected in PROTECTED_DATABASE_PATHS
        ):
            raise RuntimeError("PROTECTED_DATABASE_REJECTED")
        if database.exists():
            raise RuntimeError("TELEGRAM_DEMO_DATABASE_ALREADY_EXISTS")

        app = server.create_app({
            "DATABASE": database,
            "SECRET_KEY": secrets.token_urlsafe(64),
            "OTP_HMAC_SECRET": secrets.token_urlsafe(64),
            "TELEGRAM_WEBHOOK_SECRET": secrets.token_urlsafe(48),
            "TELEGRAM_BOT_TOKEN": bot_token,
            "TELEGRAM_BOT_USERNAME": bot_username,
            "TELEGRAM_MESSAGE_SENDER": None,
            "REGISTRATION_VERIFICATION_CHANNEL": "telegram",
            "GOOGLE_SHEETS_SYNC_ENABLED": False,
            "EMAIL_OTP_SENDER": disabled_email_sender,
            "SMTP_HOST": None,
            "SMTP_USERNAME": None,
            "SMTP_PASSWORD": None,
            "SMTP_FROM": None,
            "SESSION_COOKIE_SECURE": False,
            "RATELIMIT_STORAGE_URI": "memory://",
        })
        if normalized_path(app.config["DATABASE"]) != database_name:
            raise RuntimeError("TELEGRAM_DEMO_DATABASE_CONFIGURATION_MISMATCH")
        if not database.is_file() or path_has_reparse_point(database):
            raise RuntimeError("TELEGRAM_DEMO_DATABASE_INVALID")

        stop_event = threading.Event()
        polling_failure = []

        def polling_target():
            try:
                run_telegram_polling(app, stop_event=stop_event)
            except TelegramPollingError as error:
                polling_failure.append(type(error).__name__)
                app.logger.error(
                    "telegram_polling reason=worker_stopped error_type=%s",
                    type(error).__name__,
                )
                stop_event.set()

        polling_thread = threading.Thread(
            target=polling_target,
            name="health-monitor-telegram-polling",
            daemon=False,
        )
        polling_thread.start()
        print("Health Monitor Telegram registration demo is ready.")
        print(f"URL: http://{DEMO_HOST}:{DEMO_PORT}/register")
        print(f"Temporary database: {database}")
        print("Press Ctrl+C to stop; webhook changes are never automatic.")
        try:
            app.run(
                host=DEMO_HOST,
                port=DEMO_PORT,
                debug=False,
                use_reloader=False,
                threaded=True,
            )
        finally:
            stop_event.set()
            polling_thread.join(timeout=40)
            if polling_thread.is_alive():
                raise RuntimeError("TELEGRAM_POLLING_SHUTDOWN_TIMEOUT")
            if polling_failure:
                raise RuntimeError("TELEGRAM_POLLING_STOPPED")


if __name__ == "__main__":
    try:
        run_demo()
    except KeyboardInterrupt:
        print("Telegram registration demo stopped.")

