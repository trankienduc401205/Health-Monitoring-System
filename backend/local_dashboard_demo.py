"""Run an isolated, loopback-only Health Monitor Dashboard demonstration.

This launcher creates a new temporary SQLite database for every invocation,
seeds synthetic records, and removes the temporary directory after a normal
shutdown. It must never be used with Production or Staging data.
"""

from __future__ import annotations

import hashlib
import os
import secrets
import socket
import sys
import tempfile
from datetime import timedelta
from pathlib import Path


DEMO_HOST = "127.0.0.1"
DEMO_PORT = 8012
DEMO_DATABASE_NAME = "health_monitor_demo.db"
EXPECTED_TEMP_ROOT = Path(tempfile.gettempdir())
PROJECT_ROOT = Path(__file__).resolve().parent
EXPECTED_SERVER_MODULE = PROJECT_ROOT / "server.py"
PROTECTED_DATABASE_PATHS = (
    Path(r"D:\DA CHUYEN NGANH\esp32-http-test\esp32-http-test\health_monitor.db"),
    Path(r"D:\HealthMonitor-Staging\health_monitor_staging.db"),
)

APPLICATION_ENVIRONMENT_PREFIXES = (
    "HEALTH_MONITOR_",
    "TELEGRAM_",
    "GOOGLE_",
    "SMTP_",
    "EMAIL_",
    "FLASK_",
)
APPLICATION_ENVIRONMENT_NAMES = frozenset({
    "DATABASE",
    "DATABASE_URL",
    "DB_PATH",
    "RATELIMIT_STORAGE_URI",
    "SESSION_COOKIE_SECURE",
})


def scrub_inherited_application_environment() -> None:
    """Remove application configuration names without reading their values."""

    for name in tuple(os.environ):
        upper_name = name.upper()
        if (
            upper_name in APPLICATION_ENVIRONMENT_NAMES
            or upper_name.startswith(APPLICATION_ENVIRONMENT_PREFIXES)
        ):
            del os.environ[name]


# Environment isolation must happen before importing the Flask application.
scrub_inherited_application_environment()

import server  # noqa: E402  (intentional import after environment isolation)
from werkzeug.security import generate_password_hash  # noqa: E402


def path_has_reparse_point(path: Path) -> bool:
    stat_result = os.lstat(path)
    attributes = getattr(stat_result, "st_file_attributes", 0)
    reparse_attribute = getattr(os, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_attribute)


def validate_existing_path_components(path: Path) -> None:
    current = Path(path.anchor)
    if not current.exists():
        raise RuntimeError("DEMO_PATH_ANCHOR_MISSING")
    if path_has_reparse_point(current):
        raise RuntimeError("DEMO_PATH_REPARSE_POINT_REJECTED")

    for part in path.parts[1:]:
        current = current / part
        if not current.exists():
            break
        if path_has_reparse_point(current):
            raise RuntimeError("DEMO_PATH_REPARSE_POINT_REJECTED")


def normalized_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def validate_static_safety() -> None:
    if os.name != "nt":
        raise RuntimeError("DEMO_REQUIRES_WINDOWS")
    if normalized_path(Path(server.__file__)) != normalized_path(EXPECTED_SERVER_MODULE):
        raise RuntimeError("UNEXPECTED_SERVER_MODULE")
    if not EXPECTED_TEMP_ROOT.is_dir():
        raise RuntimeError("APPROVED_TEMP_ROOT_MISSING")
    validate_existing_path_components(EXPECTED_TEMP_ROOT)


def validate_demo_database_path(database_path: Path, workspace: Path) -> None:
    validate_existing_path_components(workspace)
    if path_has_reparse_point(workspace):
        raise RuntimeError("DEMO_WORKSPACE_REPARSE_POINT_REJECTED")

    database_name = normalized_path(database_path)
    workspace_name = normalized_path(workspace)
    temp_root_name = normalized_path(EXPECTED_TEMP_ROOT)
    if os.path.commonpath((database_name, workspace_name)) != workspace_name:
        raise RuntimeError("DEMO_DATABASE_OUTSIDE_WORKSPACE")
    if os.path.commonpath((workspace_name, temp_root_name)) != temp_root_name:
        raise RuntimeError("DEMO_WORKSPACE_OUTSIDE_APPROVED_TEMP")
    for protected_path in PROTECTED_DATABASE_PATHS:
        if database_name == normalized_path(protected_path):
            raise RuntimeError("PROTECTED_DATABASE_REJECTED")
    if database_path.exists():
        raise RuntimeError("DEMO_DATABASE_ALREADY_EXISTS")


def ensure_demo_port_available() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        probe.bind((DEMO_HOST, DEMO_PORT))


def discard_external_message(*_args, **_kwargs) -> None:
    """A deliberate no-network sender for disabled demo integrations."""


def create_demo_app(database_path: Path):
    synthetic_secret = secrets.token_urlsafe(64)
    return server.create_app({
        "DATABASE": database_path,
        "SECRET_KEY": synthetic_secret,
        "SESSION_COOKIE_SECURE": False,
        "RATELIMIT_STORAGE_URI": "memory://",
        "GOOGLE_SHEETS_SYNC_ENABLED": False,
        "TELEGRAM_BOT_TOKEN": None,
        "TELEGRAM_BOT_USERNAME": None,
        "TELEGRAM_WEBHOOK_SECRET": secrets.token_urlsafe(48),
        "TELEGRAM_MESSAGE_SENDER": discard_external_message,
        "EMAIL_OTP_SENDER": discard_external_message,
        "SMTP_HOST": None,
        "SMTP_USERNAME": None,
        "SMTP_PASSWORD": None,
        "SMTP_FROM": None,
        "OTP_HMAC_SECRET": secrets.token_urlsafe(64),
    })


def seed_synthetic_data(app) -> str:
    password = secrets.token_urlsafe(15)
    password_hash = generate_password_hash(password, method="scrypt")
    created_at = server.utc_now()
    measurement_end = created_at - timedelta(seconds=10)
    measurement_start = measurement_end - timedelta(seconds=20 * 11)
    bpm_values = (68, 69, 70, 71, 72, 73, 74, 75, 76, 77, 78, 79)
    spo2_values = (98.8, 98.6, 98.4, 98.2, 98.0, 97.8, 97.6, 97.4, 97.2, 97.0, 96.8, 96.6)

    with app.app_context(), server.open_database() as connection:
        connection.execute("BEGIN IMMEDIATE")

        populated_patient = connection.execute("""
            INSERT INTO patients (patient_code, full_name, created_at)
            VALUES (?, ?, ?)
        """, ("DEMO-001", "Người dùng Demo", created_at.isoformat()))
        populated_patient_id = populated_patient.lastrowid

        empty_patient = connection.execute("""
            INSERT INTO patients (patient_code, full_name, created_at)
            VALUES (?, ?, ?)
        """, ("DEMO-EMPTY", "Người dùng Chưa có dữ liệu", created_at.isoformat()))
        empty_patient_id = empty_patient.lastrowid

        populated_user = connection.execute("""
            INSERT INTO users (
                username, password_hash, role, is_active, created_at, patient_id
            ) VALUES (?, ?, 'patient', 1, ?, ?)
        """, (
            "demo-user",
            password_hash,
            created_at.isoformat(),
            populated_patient_id,
        ))
        populated_user_id = populated_user.lastrowid

        empty_user = connection.execute("""
            INSERT INTO users (
                username, password_hash, role, is_active, created_at, patient_id
            ) VALUES (?, ?, 'patient', 1, ?, ?)
        """, (
            "demo-empty",
            password_hash,
            created_at.isoformat(),
            empty_patient_id,
        ))
        empty_user_id = empty_user.lastrowid

        connection.execute(
            "UPDATE patients SET account_id = ? WHERE id = ?",
            (populated_user_id, populated_patient_id),
        )
        connection.execute(
            "UPDATE patients SET account_id = ? WHERE id = ?",
            (empty_user_id, empty_patient_id),
        )

        device_id = "esp32-local-demo-01"
        synthetic_api_key_hash = hashlib.sha256(secrets.token_bytes(32)).hexdigest()
        connection.execute("""
            INSERT INTO devices (
                device_id, api_key_hash, is_active, created_at, owner_user_id
            ) VALUES (?, ?, 1, ?, ?)
        """, (
            device_id,
            synthetic_api_key_hash,
            created_at.isoformat(),
            populated_user_id,
        ))

        measurement_session = connection.execute("""
            INSERT INTO measurement_sessions (
                patient_id, device_id, started_at, status
            ) VALUES (?, ?, ?, 'active')
        """, (
            populated_patient_id,
            device_id,
            measurement_start.isoformat(),
        ))
        session_id = measurement_session.lastrowid

        for index, (bpm, spo2) in enumerate(zip(bpm_values, spo2_values)):
            received_at = measurement_start + timedelta(seconds=20 * index)
            connection.execute("""
                INSERT INTO measurements (
                    device_id, bpm, spo2, demo, received_at,
                    patient_id, session_id
                ) VALUES (?, ?, ?, 1, ?, ?, ?)
            """, (
                device_id,
                bpm,
                spo2,
                received_at.isoformat(),
                populated_patient_id,
                session_id,
            ))

    verify_synthetic_database(app)
    return password


def verify_synthetic_database(app) -> None:
    expected_counts = {
        "users": 2,
        "patients": 2,
        "devices": 1,
        "measurement_sessions": 1,
        "measurements": 12,
    }
    with app.app_context(), server.open_database() as connection:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_key_violations = connection.execute(
            "PRAGMA foreign_key_check"
        ).fetchall()
        counts = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in expected_counts
        }
        ownership = connection.execute("""
            SELECT users.username, devices.device_id
            FROM devices
            JOIN users ON users.id = devices.owner_user_id
        """).fetchall()

    if integrity != "ok":
        raise RuntimeError("DEMO_DATABASE_INTEGRITY_FAILED")
    if foreign_key_violations:
        raise RuntimeError("DEMO_DATABASE_FOREIGN_KEY_FAILED")
    if counts != expected_counts:
        raise RuntimeError("DEMO_DATABASE_COUNT_MISMATCH")
    if len(ownership) != 1 or tuple(ownership[0]) != (
        "demo-user",
        "esp32-local-demo-01",
    ):
        raise RuntimeError("DEMO_OWNERSHIP_VERIFICATION_FAILED")


def run_demo() -> None:
    validate_static_safety()
    ensure_demo_port_available()

    with tempfile.TemporaryDirectory(
        prefix="health-monitor-web-demo-",
        dir=EXPECTED_TEMP_ROOT,
    ) as temporary_directory:
        workspace = Path(temporary_directory)
        database_path = workspace / DEMO_DATABASE_NAME
        validate_demo_database_path(database_path, workspace)

        app = create_demo_app(database_path)
        if normalized_path(Path(app.config["DATABASE"])) != normalized_path(database_path):
            raise RuntimeError("DEMO_DATABASE_CONFIGURATION_MISMATCH")
        if not database_path.is_file() or path_has_reparse_point(database_path):
            raise RuntimeError("DEMO_DATABASE_FILE_INVALID")

        password = seed_synthetic_data(app)
        print("Health Monitor local synthetic demo is ready.")
        print(f"URL: http://{DEMO_HOST}:{DEMO_PORT}/login")
        print("Account with data: demo-user")
        print("Empty account: demo-empty")
        print(f"Temporary demo password: {password}")
        print(f"Temporary database: {database_path}")
        print("Press Ctrl+C to stop; no automatic retry is configured.")

        app.run(
            host=DEMO_HOST,
            port=DEMO_PORT,
            debug=False,
            use_reloader=False,
            threaded=True,
        )


if __name__ == "__main__":
    try:
        run_demo()
    except KeyboardInterrupt:
        print("Local demo stopped.")
    except Exception as error:
        print(f"LOCAL_DEMO_STARTUP_FAILED: {type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
