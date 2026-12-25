"""Run an isolated, LAN-bound Health Monitor ESP32 demonstration.

The launcher creates a new temporary SQLite database for every invocation,
seeds one synthetic patient account and one owned device, and binds Flask only
to an explicitly selected private IPv4 address assigned to this computer.
It never reads Production or Staging SQLite and never starts external workers.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
import getpass
import hashlib
import importlib
import ipaddress
import os
from pathlib import Path
import re
import secrets
import socket
import sys
import tempfile
import threading
from typing import Any, Iterator


DEFAULT_PORT = 8014
DEMO_DATABASE_NAME = "health_monitor_lan_demo.db"
DEMO_USERNAME = "lan-demo-user"
EXPECTED_TEMP_ROOT = Path(tempfile.gettempdir())
PROJECT_ROOT = Path(__file__).resolve().parent
EXPECTED_SERVER_MODULE = PROJECT_ROOT / "server.py"
APPROVED_ARTIFACT_PATH = PROJECT_ROOT.parent / "data" / "health_monitor_trends_v2.joblib"
APPROVED_ARTIFACT_SHA256 = (
    "1ae5e13a9415ed0f10eabced79bf1e94c6fb439655ae28889ea828be9fd8c742"
)
PROTECTED_DATABASE_PATHS = (
    PROJECT_ROOT / "health_monitor.db",
    Path(r"D:\HealthMonitor-Staging\health_monitor_staging.db"),
)
DEVICE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,100}$")
MINIMUM_DEVICE_KEY_LENGTH = 32
MAXIMUM_DEVICE_KEY_LENGTH = 256
MAXIMUM_GOOGLE_CREDENTIALS_SIZE = 128 * 1024
GOOGLE_SHEET_ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{20,200}$")

DATABASE_OVERRIDE_NAMES = frozenset({
    "DATABASE",
    "DATABASE_URL",
    "DB_PATH",
    "HEALTH_MONITOR_DATABASE",
    "HEALTH_MONITOR_STAGING_DATABASE",
})
APPLICATION_ENVIRONMENT_PREFIXES = (
    "HEALTH_MONITOR_",
    "TELEGRAM_",
    "GOOGLE_",
    "SMTP_",
    "EMAIL_",
    "FLASK_",
    "AI_TRENDS_",
)
APPLICATION_ENVIRONMENT_NAMES = frozenset({
    "DATABASE",
    "DATABASE_URL",
    "DB_PATH",
    "RATELIMIT_STORAGE_URI",
    "SESSION_COOKIE_SECURE",
})


@dataclass(frozen=True)
class DemoRuntime:
    app: Any
    workspace: Path
    database: Path
    username: str
    password: str
    device_id: str


@dataclass(frozen=True)
class GoogleSheetsOptions:
    enabled: bool = False
    credentials_path: Path | None = None
    sheet_id: str | None = None


def normalized_path(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def path_has_reparse_point(path: Path) -> bool:
    details = os.lstat(path)
    attributes = getattr(details, "st_file_attributes", 0)
    reparse_attribute = getattr(os, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    return bool(attributes & reparse_attribute)


def validate_existing_path_components(path: Path) -> None:
    absolute = Path(os.path.abspath(os.fspath(path)))
    current = Path(absolute.anchor)
    if not current.exists() or path_has_reparse_point(current):
        raise RuntimeError("LAN_DEMO_PATH_INVALID")
    for part in absolute.parts[1:]:
        current = current / part
        if not current.exists():
            break
        if path_has_reparse_point(current):
            raise RuntimeError("LAN_DEMO_REPARSE_POINT_REJECTED")


def validate_private_lan_host(host: str, socket_factory=socket.socket) -> str:
    try:
        address = ipaddress.ip_address(host)
    except ValueError as exc:
        raise ValueError("host must be an explicit IPv4 address") from exc
    if not isinstance(address, ipaddress.IPv4Address):
        raise ValueError("host must be IPv4")
    if (
        not address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_unspecified
        or address.is_multicast
        or address.is_reserved
    ):
        raise ValueError("host must be a private, non-loopback LAN IPv4")

    probe = socket_factory(socket.AF_INET, socket.SOCK_STREAM)
    try:
        probe.bind((str(address), 0))
    except OSError as exc:
        raise ValueError("host is not assigned to this computer") from exc
    finally:
        probe.close()
    return str(address)


def validate_port(port: int) -> int:
    if isinstance(port, bool) or not 1024 <= int(port) <= 65535:
        raise ValueError("port must be between 1024 and 65535")
    return int(port)


def ensure_port_available(host: str, port: int) -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        probe.bind((host, port))


def validate_device_id(device_id: str) -> str:
    candidate = device_id.strip() if isinstance(device_id, str) else ""
    if DEVICE_ID_PATTERN.fullmatch(candidate) is None:
        raise ValueError("device-id has an unsupported format")
    return candidate


def validate_device_api_key(api_key: str) -> None:
    if not isinstance(api_key, str) or not (
        MINIMUM_DEVICE_KEY_LENGTH <= len(api_key) <= MAXIMUM_DEVICE_KEY_LENGTH
    ):
        raise ValueError("demo Device API Key must contain 32 to 256 characters")
    if api_key.strip() != api_key or any(character.isspace() for character in api_key):
        raise ValueError("demo Device API Key must not contain whitespace")


def validate_google_sheets_options(
    *,
    enabled: bool,
    credentials_path=None,
    sheet_id=None,
) -> GoogleSheetsOptions:
    if not enabled:
        if credentials_path is not None or sheet_id is not None:
            raise ValueError("Google Sheets options require --enable-google-sheets")
        return GoogleSheetsOptions()

    if credentials_path is None or not isinstance(sheet_id, str):
        raise ValueError("Google Sheets credentials and sheet ID are required")
    if GOOGLE_SHEET_ID_PATTERN.fullmatch(sheet_id) is None:
        raise ValueError("Google Sheet ID has an unsupported format")

    credential_file = Path(credentials_path)
    if not credential_file.is_absolute():
        raise ValueError("Google credentials path must be absolute")
    validate_existing_path_components(credential_file)
    if (
        not credential_file.is_file()
        or credential_file.is_symlink()
        or path_has_reparse_point(credential_file)
    ):
        raise RuntimeError("GOOGLE_CREDENTIALS_FILE_INVALID")
    size = credential_file.stat().st_size
    if size <= 0 or size > MAXIMUM_GOOGLE_CREDENTIALS_SIZE:
        raise RuntimeError("GOOGLE_CREDENTIALS_FILE_SIZE_INVALID")

    return GoogleSheetsOptions(
        enabled=True,
        credentials_path=credential_file.resolve(),
        sheet_id=sheet_id,
    )


def validate_no_database_overrides(environment=None) -> None:
    source = os.environ if environment is None else environment
    names = {str(name).upper() for name in source}
    if names.intersection(DATABASE_OVERRIDE_NAMES):
        raise RuntimeError("DATABASE_CONFIGURATION_OVERRIDE_REJECTED")
    if any(name.startswith("HEALTH_MONITOR_") and "DATABASE" in name for name in names):
        raise RuntimeError("DATABASE_CONFIGURATION_OVERRIDE_REJECTED")


def scrub_inherited_application_environment() -> None:
    for name in tuple(os.environ):
        upper_name = name.upper()
        if (
            upper_name in APPLICATION_ENVIRONMENT_NAMES
            or upper_name.startswith(APPLICATION_ENVIRONMENT_PREFIXES)
        ):
            del os.environ[name]


def validate_artifact(
    path: Path = APPROVED_ARTIFACT_PATH,
    expected_sha256: str = APPROVED_ARTIFACT_SHA256,
) -> Path:
    artifact = Path(path)
    if not artifact.is_absolute():
        raise RuntimeError("AI_ARTIFACT_PATH_NOT_ABSOLUTE")
    validate_existing_path_components(artifact)
    if not artifact.is_file() or artifact.is_symlink() or path_has_reparse_point(artifact):
        raise RuntimeError("AI_ARTIFACT_FILE_INVALID")
    digest = hashlib.sha256()
    with artifact.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    if not secrets.compare_digest(digest.hexdigest(), expected_sha256.lower()):
        raise RuntimeError("AI_ARTIFACT_HASH_MISMATCH")
    return artifact.resolve()


def validate_database_path(database: Path, workspace: Path) -> None:
    validate_existing_path_components(workspace)
    if path_has_reparse_point(workspace):
        raise RuntimeError("LAN_DEMO_WORKSPACE_REPARSE_POINT_REJECTED")

    database_name = normalized_path(database)
    workspace_name = normalized_path(workspace)
    temp_root_name = normalized_path(workspace.parent)
    try:
        database_common = os.path.commonpath((database_name, workspace_name))
        workspace_common = os.path.commonpath((workspace_name, temp_root_name))
    except ValueError as exc:
        raise RuntimeError("LAN_DEMO_DATABASE_OUTSIDE_WORKSPACE") from exc
    if database_common != workspace_name:
        raise RuntimeError("LAN_DEMO_DATABASE_OUTSIDE_WORKSPACE")
    if workspace_common != temp_root_name:
        raise RuntimeError("LAN_DEMO_WORKSPACE_OUTSIDE_TEMP_ROOT")
    for protected in PROTECTED_DATABASE_PATHS:
        if database_name == normalized_path(protected):
            raise RuntimeError("PROTECTED_DATABASE_REJECTED")
    if database.exists():
        raise RuntimeError("LAN_DEMO_DATABASE_ALREADY_EXISTS")


def import_server_after_database_isolation(database: Path):
    if "server" in sys.modules:
        raise RuntimeError("SERVER_IMPORTED_BEFORE_DATABASE_ISOLATION")
    if database.exists():
        raise RuntimeError("LAN_DEMO_DATABASE_PREMATURELY_CREATED")
    scrub_inherited_application_environment()
    server = importlib.import_module("server")
    if normalized_path(Path(server.__file__)) != normalized_path(EXPECTED_SERVER_MODULE):
        raise RuntimeError("UNEXPECTED_SERVER_MODULE")
    if database.exists():
        raise RuntimeError("SERVER_IMPORT_TOUCHED_DATABASE")
    return server


def disabled_external_sender(*_args, **_kwargs):
    raise RuntimeError("EXTERNAL_INTEGRATION_DISABLED_IN_LAN_DEMO")


def create_demo_app(server, database: Path, artifact: Path):
    return server.create_app({
        "DATABASE": database,
        "SECRET_KEY": secrets.token_urlsafe(64),
        "SESSION_COOKIE_SECURE": False,
        "RATELIMIT_STORAGE_URI": "memory://",
        "GOOGLE_SHEETS_SYNC_ENABLED": False,
        "TELEGRAM_BOT_TOKEN": None,
        "TELEGRAM_BOT_USERNAME": None,
        "TELEGRAM_WEBHOOK_SECRET": secrets.token_urlsafe(48),
        "TELEGRAM_MESSAGE_SENDER": disabled_external_sender,
        "EMAIL_OTP_SENDER": disabled_external_sender,
        "SMTP_HOST": None,
        "SMTP_USERNAME": None,
        "SMTP_PASSWORD": None,
        "SMTP_FROM": None,
        "OTP_HMAC_SECRET": secrets.token_urlsafe(64),
        "AI_TRENDS_MODE": "trusted_artifact",
        "AI_TRENDS_ARTIFACT_PATH": str(artifact),
    })


@contextmanager
def managed_google_sheets_worker(
    database: Path,
    options: GoogleSheetsOptions,
    *,
    worker_starter=None,
    service_builder=None,
    poll_seconds=5,
    shutdown_timeout=30,
):
    if not options.enabled:
        yield None
        return

    if options.credentials_path is None or options.sheet_id is None:
        raise RuntimeError("GOOGLE_SHEETS_OPTIONS_INCOMPLETE")
    if worker_starter is None or service_builder is None:
        from google_sheets_sync import (
            build_google_sheets_service,
            start_google_sheets_worker,
        )

        worker_starter = worker_starter or start_google_sheets_worker
        service_builder = service_builder or build_google_sheets_service

    stop_event = threading.Event()
    service_factory = partial(service_builder, options.credentials_path)
    synchronizer, thread = worker_starter(
        database,
        options.sheet_id,
        stop_event=stop_event,
        service_factory=service_factory,
        poll_seconds=poll_seconds,
    )
    try:
        yield synchronizer
    finally:
        stop_event.set()
        thread.join(timeout=shutdown_timeout)
        if thread.is_alive():
            raise RuntimeError("GOOGLE_SHEETS_WORKER_SHUTDOWN_TIMEOUT")
        synchronizer.release_lease()


def seed_synthetic_owner(server, app, device_id: str, api_key: str) -> str:
    validate_device_api_key(api_key)
    api_key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    password = secrets.token_urlsafe(18)
    password_hash = server.generate_password_hash(password, method="scrypt")
    created_at = server.utc_now().isoformat()

    with app.app_context(), server.open_database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        patient = connection.execute("""
            INSERT INTO patients (patient_code, full_name, created_at)
            VALUES ('LAN-DEMO-001', 'LAN Device Demo User', ?)
        """, (created_at,))
        patient_id = patient.lastrowid
        user = connection.execute("""
            INSERT INTO users (
                username, password_hash, role, is_active, created_at, patient_id
            ) VALUES (?, ?, 'patient', 1, ?, ?)
        """, (DEMO_USERNAME, password_hash, created_at, patient_id))
        user_id = user.lastrowid
        connection.execute(
            "UPDATE patients SET account_id = ? WHERE id = ?",
            (user_id, patient_id),
        )
        connection.execute("""
            INSERT INTO devices (
                device_id, api_key_hash, is_active, created_at, owner_user_id
            ) VALUES (?, ?, 1, ?, ?)
        """, (device_id, api_key_hash, created_at, user_id))

    verify_seeded_database(server, app, device_id, api_key_hash)
    return password


def verify_seeded_database(server, app, device_id: str, api_key_hash: str) -> None:
    expected_counts = {
        "users": 1,
        "patients": 1,
        "devices": 1,
        "measurement_sessions": 0,
        "measurements": 0,
        "google_sheets_outbox": 0,
    }
    with app.app_context(), server.open_database() as connection:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_key_violations = connection.execute("PRAGMA foreign_key_check").fetchall()
        counts = {
            table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in expected_counts
        }
        ownership = connection.execute("""
            SELECT d.device_id, d.api_key_hash, d.is_active, d.owner_user_id,
                   u.username, u.patient_id, p.account_id
            FROM devices AS d
            JOIN users AS u ON u.id = d.owner_user_id
            JOIN patients AS p ON p.id = u.patient_id
            WHERE d.device_id = ?
        """, (device_id,)).fetchone()

    if integrity != "ok" or foreign_key_violations:
        raise RuntimeError("LAN_DEMO_DATABASE_INTEGRITY_FAILED")
    if counts != expected_counts:
        raise RuntimeError("LAN_DEMO_DATABASE_COUNT_MISMATCH")
    if (
        ownership is None
        or ownership["username"] != DEMO_USERNAME
        or not bool(ownership["is_active"])
        or ownership["owner_user_id"] != ownership["account_id"]
        or not secrets.compare_digest(ownership["api_key_hash"], api_key_hash)
    ):
        raise RuntimeError("LAN_DEMO_DEVICE_OWNERSHIP_FAILED")


@contextmanager
def isolated_demo_runtime(
    *,
    device_id: str,
    api_key: str,
    artifact_path: Path = APPROVED_ARTIFACT_PATH,
    artifact_sha256: str = APPROVED_ARTIFACT_SHA256,
    temp_root: Path = EXPECTED_TEMP_ROOT,
    server_module=None,
) -> Iterator[DemoRuntime]:
    root = Path(temp_root)
    if not root.is_dir():
        raise RuntimeError("LAN_DEMO_TEMP_ROOT_MISSING")
    validate_existing_path_components(root)
    artifact = validate_artifact(Path(artifact_path), artifact_sha256)

    with tempfile.TemporaryDirectory(
        prefix="health-monitor-lan-demo-",
        dir=root,
    ) as temporary_directory:
        workspace = Path(temporary_directory)
        database = workspace / DEMO_DATABASE_NAME
        validate_database_path(database, workspace)

        server = server_module or import_server_after_database_isolation(database)
        app = create_demo_app(server, database, artifact)
        if normalized_path(Path(app.config["DATABASE"])) != normalized_path(database):
            raise RuntimeError("LAN_DEMO_DATABASE_CONFIGURATION_MISMATCH")
        if not database.is_file() or path_has_reparse_point(database):
            raise RuntimeError("LAN_DEMO_DATABASE_FILE_INVALID")

        password = seed_synthetic_owner(server, app, device_id, api_key)
        yield DemoRuntime(
            app=app,
            workspace=workspace,
            database=database,
            username=DEMO_USERNAME,
            password=password,
            device_id=device_id,
        )


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run an isolated Health Monitor ESP32 LAN demonstration."
    )
    parser.add_argument("--host", required=True, help="Private IPv4 assigned to this laptop")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--device-id", required=True)
    parser.add_argument("--enable-google-sheets", action="store_true")
    parser.add_argument("--google-credentials", type=Path)
    parser.add_argument("--google-sheet-id")
    return parser


def run_demo(arguments=None) -> None:
    options = build_argument_parser().parse_args(arguments)
    host = validate_private_lan_host(options.host)
    port = validate_port(options.port)
    device_id = validate_device_id(options.device_id)
    google_sheets = validate_google_sheets_options(
        enabled=options.enable_google_sheets,
        credentials_path=options.google_credentials,
        sheet_id=options.google_sheet_id,
    )
    validate_no_database_overrides()
    validate_artifact()
    ensure_port_available(host, port)

    api_key = getpass.getpass("Short-lived demo Device API Key: ")
    validate_device_api_key(api_key)
    try:
        with isolated_demo_runtime(device_id=device_id, api_key=api_key) as runtime:
            api_key = None
            with managed_google_sheets_worker(runtime.database, google_sheets):
                print("Health Monitor isolated LAN device demo is ready.")
                print(f"Browser URL: http://{host}:{port}/login")
                print(f"ESP32 server URL: http://{host}:{port}")
                print(f"Demo username: {runtime.username}")
                print(f"Temporary demo password: {runtime.password}")
                print(f"Temporary database: {runtime.database}")
                print("AI mode: trusted_artifact")
                print(
                    "Google Sheets sync: "
                    + ("enabled" if google_sheets.enabled else "disabled")
                )
                print("Telegram and Email integrations: disabled")
                print("Press Ctrl+C once for graceful cleanup; no retry is configured.")
                runtime.app.run(
                    host=host,
                    port=port,
                    debug=False,
                    use_reloader=False,
                    threaded=True,
                )
    finally:
        api_key = None


if __name__ == "__main__":
    try:
        run_demo()
    except KeyboardInterrupt:
        print("LAN device demo stopped; temporary workspace cleaned.")
    except Exception as error:
        print(f"LAN_DEMO_STARTUP_FAILED: {type(error).__name__}", file=sys.stderr)
        raise SystemExit(1) from None
