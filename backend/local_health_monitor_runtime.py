"""Persistent, explicitly configured Health Monitor LAN runtime.

This launcher never selects the repository Production database or the Staging
database.  A new database is initialized once outside the repository, marked
``environment=local_runtime``, and reused on every later invocation.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import getpass
import hashlib
import importlib
import os
from pathlib import Path
import secrets
import sqlite3
import sys
import threading
import uuid

import local_lan_device_demo as lan_support


RUNTIME_PORT = 8014
RUNTIME_ENVIRONMENT = "local_runtime"
RUNTIME_FORMAT_VERSION = "1"
PROJECT_ROOT = Path(__file__).resolve().parent
EXPECTED_SERVER_MODULE = PROJECT_ROOT / "server.py"
PROTECTED_DATABASE_PATHS = (
    PROJECT_ROOT / "health_monitor.db",
    Path(r"D:\HealthMonitor-Staging\health_monitor_staging.db"),
)
REQUIRED_SECRET_ENVIRONMENT = (
    "HEALTH_MONITOR_SECRET_KEY",
    "HEALTH_MONITOR_OTP_SECRET",
    "TELEGRAM_WEBHOOK_SECRET",
    "TELEGRAM_BOT_TOKEN",
    "TELEGRAM_BOT_USERNAME",
)
DATABASE_OVERRIDE_NAMES = frozenset({
    "DATABASE",
    "DATABASE_URL",
    "DB_PATH",
    "HEALTH_MONITOR_DATABASE",
    "HEALTH_MONITOR_STAGING_DATABASE",
})
SQLITE_INTEGER_MIN = -(1 << 63)
SQLITE_INTEGER_MAX = (1 << 63) - 1


class PersistentRuntimeError(RuntimeError):
    """Fail-closed runtime configuration or lifecycle error."""


class RuntimeOperationError(PersistentRuntimeError):
    """Non-sensitive diagnostic wrapper for one named runtime operation."""

    def __init__(self, stage: str, error: BaseException):
        self.stage = stage
        self.error_type = type(error).__name__
        self.winerror = None
        self.errno = None
        self.sqlite_errorcode = None

        current = error
        visited = set()
        while current is not None and id(current) not in visited:
            visited.add(id(current))
            if self.winerror is None:
                value = getattr(current, "winerror", None)
                if isinstance(value, int):
                    self.winerror = value
            if self.errno is None:
                value = getattr(current, "errno", None)
                if isinstance(value, int):
                    self.errno = value
            if self.sqlite_errorcode is None:
                value = getattr(current, "sqlite_errorcode", None)
                if isinstance(value, int):
                    self.sqlite_errorcode = value
            current = current.__cause__ or current.__context__

        super().__init__(stage)


@contextmanager
def diagnostic_stage(stage: str):
    """Attach a fixed reason code without retaining sensitive error text."""
    try:
        yield
    except RuntimeOperationError:
        raise
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException as error:
        raise RuntimeOperationError(stage, error) from None


def _normalized(path: Path) -> str:
    return os.path.normcase(os.path.abspath(os.fspath(path)))


def _same_file_if_present(left: Path, right: Path) -> bool:
    try:
        return left.exists() and right.exists() and os.path.samefile(left, right)
    except OSError as exc:
        raise PersistentRuntimeError("DATABASE_FILE_IDENTITY_CHECK_FAILED") from exc


def validate_persistent_database_path(database_path) -> tuple[Path, bool]:
    supplied = Path(database_path)
    if not supplied.is_absolute():
        raise PersistentRuntimeError("PERSISTENT_DATABASE_PATH_NOT_ABSOLUTE")
    try:
        parent = supplied.parent.resolve(strict=True)
    except (FileNotFoundError, OSError) as exc:
        raise PersistentRuntimeError("PERSISTENT_DATABASE_PARENT_MISSING") from exc
    lan_support.validate_existing_path_components(parent)
    if not parent.is_dir() or lan_support.path_has_reparse_point(parent):
        raise PersistentRuntimeError("PERSISTENT_DATABASE_PARENT_INVALID")

    database = parent / supplied.name
    project_name = _normalized(PROJECT_ROOT)
    database_name = _normalized(database)
    try:
        if os.path.commonpath((database_name, project_name)) == project_name:
            raise PersistentRuntimeError("DATABASE_INSIDE_SOURCE_REPOSITORY_REJECTED")
    except ValueError:
        pass

    for protected in PROTECTED_DATABASE_PATHS:
        if database_name == _normalized(protected):
            raise PersistentRuntimeError("PROTECTED_DATABASE_REJECTED")
        if _same_file_if_present(database, protected):
            raise PersistentRuntimeError("PROTECTED_DATABASE_ALIAS_REJECTED")

    exists = database.exists()
    if exists and (
        not database.is_file()
        or database.is_symlink()
        or lan_support.path_has_reparse_point(database)
    ):
        raise PersistentRuntimeError("PERSISTENT_DATABASE_FILE_INVALID")
    return database, exists


def validate_environment() -> dict[str, str]:
    upper_names = {name.upper() for name in os.environ}
    if upper_names.intersection(DATABASE_OVERRIDE_NAMES) or any(
        name.startswith("HEALTH_MONITOR_") and "DATABASE" in name
        for name in upper_names
    ):
        raise PersistentRuntimeError("DATABASE_ENVIRONMENT_OVERRIDE_REJECTED")

    values = {}
    for name in REQUIRED_SECRET_ENVIRONMENT:
        value = os.environ.get(name)
        if not isinstance(value, str) or not value:
            raise PersistentRuntimeError(f"REQUIRED_CONFIGURATION_MISSING_{name}")
        values[name] = value
    return values


def import_server_safely():
    server = importlib.import_module("server")
    if _normalized(Path(server.__file__)) != _normalized(EXPECTED_SERVER_MODULE):
        raise PersistentRuntimeError("UNEXPECTED_SERVER_MODULE")
    return server


def _open_database_read_only(database: Path):
    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=5)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def verify_runtime_database(
    database: Path,
    device_id: str,
    expected_google_sheet_id: str | None = None,
) -> None:
    connection = _open_database_read_only(database)
    try:
        integrity = connection.execute("PRAGMA integrity_check").fetchone()[0]
        foreign_key_violations = connection.execute(
            "PRAGMA foreign_key_check"
        ).fetchall()
        marker = connection.execute(
            "SELECT value FROM environment_metadata WHERE key = 'environment'"
        ).fetchone()
        version = connection.execute(
            "SELECT value FROM environment_metadata WHERE key = 'runtime_format_version'"
        ).fetchone()
        sheet_binding = connection.execute(
            "SELECT value FROM environment_metadata WHERE key = 'google_sheet_id_sha256'"
        ).fetchone()
        device = connection.execute(
            """
            SELECT device_id, api_key_hash, is_active, owner_user_id
            FROM devices WHERE device_id = ?
            """,
            (device_id,),
        ).fetchone()
    except sqlite3.Error as exc:
        raise PersistentRuntimeError("PERSISTENT_DATABASE_VALIDATION_FAILED") from exc
    finally:
        connection.close()

    if integrity != "ok" or foreign_key_violations:
        raise PersistentRuntimeError("PERSISTENT_DATABASE_INTEGRITY_FAILED")
    if marker is None or marker["value"] != RUNTIME_ENVIRONMENT:
        raise PersistentRuntimeError("PERSISTENT_DATABASE_MARKER_INVALID")
    if version is None or version["value"] != RUNTIME_FORMAT_VERSION:
        raise PersistentRuntimeError("PERSISTENT_DATABASE_VERSION_UNSUPPORTED")
    if sheet_binding is None or len(sheet_binding["value"]) != 64:
        raise PersistentRuntimeError("PERSISTENT_GOOGLE_SHEET_BINDING_INVALID")
    if expected_google_sheet_id is not None:
        expected_binding = hashlib.sha256(
            expected_google_sheet_id.encode("utf-8")
        ).hexdigest()
        if not secrets.compare_digest(sheet_binding["value"], expected_binding):
            raise PersistentRuntimeError("PERSISTENT_GOOGLE_SHEET_BINDING_MISMATCH")
    if (
        device is None
        or not bool(device["is_active"])
        or not isinstance(device["api_key_hash"], str)
        or len(device["api_key_hash"]) != 64
    ):
        raise PersistentRuntimeError("PERSISTENT_DEVICE_CONFIGURATION_INVALID")


def initialize_new_runtime_database(
    server,
    database: Path,
    device_id: str,
    device_api_key: str,
    google_sheet_id: str,
) -> None:
    with diagnostic_stage("first_run.validate_device_api_key"):
        lan_support.validate_device_api_key(device_api_key)
    api_key_hash = hashlib.sha256(device_api_key.encode("utf-8")).hexdigest()
    pending = database.with_name(f".{database.name}.{uuid.uuid4().hex}.pending")
    created_paths = [pending]
    descriptor = None
    try:
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        with diagnostic_stage("first_run.create_pending_database_file"):
            descriptor = os.open(pending, flags, 0o600)
            os.close(descriptor)
            descriptor = None

        with diagnostic_stage("first_run.initialize_sqlite_schema"):
            server.initialize_database(pending)

        with diagnostic_stage("first_run.write_runtime_metadata_and_device"):
            connection = sqlite3.connect(pending, timeout=5)
            try:
                connection.execute("PRAGMA foreign_keys = ON")
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    CREATE TABLE environment_metadata (
                        key TEXT PRIMARY KEY,
                        value TEXT NOT NULL
                    )
                    """
                )
                connection.executemany(
                    "INSERT INTO environment_metadata (key, value) VALUES (?, ?)",
                    (
                        ("environment", RUNTIME_ENVIRONMENT),
                        ("runtime_format_version", RUNTIME_FORMAT_VERSION),
                        (
                            "google_sheet_id_sha256",
                            hashlib.sha256(
                                google_sheet_id.encode("utf-8")
                            ).hexdigest(),
                        ),
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO devices (
                        device_id, api_key_hash, is_active, created_at, owner_user_id
                    ) VALUES (?, ?, 1, ?, NULL)
                    """,
                    (device_id, api_key_hash, server.utc_now().isoformat()),
                )
                integrity = connection.execute(
                    "PRAGMA integrity_check"
                ).fetchone()[0]
                foreign_key_violations = connection.execute(
                    "PRAGMA foreign_key_check"
                ).fetchall()
                if integrity != "ok" or foreign_key_violations:
                    raise PersistentRuntimeError("NEW_DATABASE_INTEGRITY_FAILED")
                connection.commit()
            except BaseException:
                connection.rollback()
                raise
            finally:
                connection.close()

        with diagnostic_stage("first_run.publish_persistent_database"):
            if database.exists():
                raise PersistentRuntimeError(
                    "PERSISTENT_DATABASE_APPEARED_DURING_CREATION"
                )
            os.rename(pending, database)
            created_paths.clear()
    except BaseException:
        if descriptor is not None:
            os.close(descriptor)
        for path in (
            pending,
            Path(os.fspath(pending) + "-journal"),
            Path(os.fspath(pending) + "-wal"),
            Path(os.fspath(pending) + "-shm"),
        ):
            if path in created_paths or path.name.startswith(pending.name):
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
        raise
    finally:
        device_api_key = None

    with diagnostic_stage("first_run.verify_persistent_database"):
        verify_runtime_database(database, device_id, google_sheet_id)


def create_runtime_app(server, database: Path, artifact: Path, secrets_config):
    app = server.create_app({
        "DATABASE": database,
        "SECRET_KEY": secrets_config["HEALTH_MONITOR_SECRET_KEY"],
        "OTP_HMAC_SECRET": secrets_config["HEALTH_MONITOR_OTP_SECRET"],
        "TELEGRAM_WEBHOOK_SECRET": secrets_config["TELEGRAM_WEBHOOK_SECRET"],
        "TELEGRAM_BOT_TOKEN": secrets_config["TELEGRAM_BOT_TOKEN"],
        "TELEGRAM_BOT_USERNAME": secrets_config["TELEGRAM_BOT_USERNAME"],
        "TELEGRAM_MESSAGE_SENDER": None,
        "REGISTRATION_VERIFICATION_CHANNEL": "telegram",
        "GOOGLE_SHEETS_SYNC_ENABLED": False,
        "EMAIL_OTP_SENDER": lan_support.disabled_external_sender,
        "SMTP_HOST": None,
        "SMTP_USERNAME": None,
        "SMTP_PASSWORD": None,
        "SMTP_FROM": None,
        "SESSION_COOKIE_SECURE": False,
        "RATELIMIT_STORAGE_URI": "memory://",
        "AI_TRENDS_MODE": "trusted_artifact",
        "AI_TRENDS_ARTIFACT_PATH": str(artifact),
    })
    if _normalized(Path(app.config["DATABASE"])) != _normalized(database):
        raise PersistentRuntimeError("PERSISTENT_DATABASE_CONFIGURATION_MISMATCH")
    return app


def claim_device_owner(server, app, device_id: str, username: str) -> str:
    candidate = username.strip() if isinstance(username, str) else ""
    if not server.valid_username(candidate):
        raise PersistentRuntimeError("CLAIM_USERNAME_INVALID")

    with app.app_context(), server.open_database() as connection:
        connection.execute("BEGIN IMMEDIATE")
        device = connection.execute(
            "SELECT owner_user_id FROM devices WHERE device_id = ?",
            (device_id,),
        ).fetchone()
        owner = connection.execute(
            """
            SELECT u.id, u.patient_id, u.is_active, p.account_id
            FROM users AS u
            JOIN patients AS p ON p.id = u.patient_id
            WHERE u.username = ? COLLATE NOCASE
            """,
            (candidate,),
        ).fetchone()
        if device is None:
            raise PersistentRuntimeError("CLAIM_DEVICE_NOT_FOUND")
        if (
            owner is None
            or not bool(owner["is_active"])
            or owner["patient_id"] is None
            or owner["account_id"] != owner["id"]
        ):
            raise PersistentRuntimeError("CLAIM_ACTIVE_PATIENT_ACCOUNT_NOT_FOUND")
        if device["owner_user_id"] is not None:
            if device["owner_user_id"] == owner["id"]:
                return "already_linked"
            raise PersistentRuntimeError("CLAIM_DEVICE_OWNED_BY_ANOTHER_USER")
        other_device = connection.execute(
            "SELECT device_id FROM devices WHERE owner_user_id = ? LIMIT 1",
            (owner["id"],),
        ).fetchone()
        if other_device is not None:
            raise PersistentRuntimeError("CLAIM_USER_ALREADY_OWNS_DEVICE")
        conflict = connection.execute(
            """
            SELECT id FROM measurement_sessions
            WHERE device_id = ? AND status = 'active' AND patient_id != ?
            LIMIT 1
            """,
            (device_id, owner["patient_id"]),
        ).fetchone()
        if conflict is not None:
            raise PersistentRuntimeError("CLAIM_CONFLICTING_ACTIVE_SESSION")
        cursor = connection.execute(
            """
            UPDATE devices SET owner_user_id = ?
            WHERE device_id = ? AND owner_user_id IS NULL AND is_active = 1
            """,
            (owner["id"], device_id),
        )
        if cursor.rowcount != 1:
            raise PersistentRuntimeError("CLAIM_CONCURRENT_UPDATE_REJECTED")
    return "linked"


@contextmanager
def managed_telegram_polling(app, enabled: bool):
    if not enabled:
        yield None
        return

    from telegram_polling import TelegramPollingError, run_telegram_polling

    stop_event = threading.Event()
    failure = []

    def polling_target():
        try:
            run_telegram_polling(app, stop_event=stop_event)
        except TelegramPollingError as error:
            failure.append(type(error).__name__)
            app.logger.error(
                "telegram_polling reason=worker_stopped error_type=%s",
                type(error).__name__,
            )
            stop_event.set()

    thread = threading.Thread(
        target=polling_target,
        name="health-monitor-persistent-telegram-polling",
        daemon=False,
    )
    thread.start()
    try:
        yield thread
    finally:
        stop_event.set()
        thread.join(timeout=40)
        if thread.is_alive():
            raise PersistentRuntimeError("TELEGRAM_POLLING_SHUTDOWN_TIMEOUT")
        if failure:
            raise PersistentRuntimeError("TELEGRAM_POLLING_STOPPED")


def build_parser():
    parser = argparse.ArgumentParser(
        description="Run the persistent Health Monitor LAN application."
    )
    parser.add_argument("--host", required=True)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--device-id", required=True)
    parser.add_argument("--claim-username")
    parser.add_argument("--enable-telegram-polling", action="store_true")
    parser.add_argument("--enable-google-sheets", action="store_true")
    parser.add_argument("--google-credentials", type=Path)
    parser.add_argument("--google-sheet-id")
    parser.add_argument(
        "--provision-admin",
        action="store_true",
        help="Provision one read-only ADMIN and exit without starting Flask.",
    )
    parser.add_argument(
        "--transfer-existing-patient-telegram",
        action="store_true",
        help=(
            "Transfer the single verified active-patient Telegram link to the "
            "new ADMIN in the same transaction."
        ),
    )
    return parser


def _admin_preservation_snapshot(connection):
    return {
        "patients": connection.execute(
            "SELECT id, account_id FROM patients ORDER BY id"
        ).fetchall(),
        "patient_users": connection.execute(
            "SELECT id, patient_id, is_active FROM users "
            "WHERE role = 'patient' ORDER BY id"
        ).fetchall(),
        "devices": connection.execute(
            "SELECT device_id, owner_user_id, is_active FROM devices ORDER BY device_id"
        ).fetchall(),
        "sessions": connection.execute(
            "SELECT id, patient_id, device_id, status FROM measurement_sessions ORDER BY id"
        ).fetchall(),
        "measurement_ownership": connection.execute(
            "SELECT patient_id, session_id, COUNT(*) FROM measurements "
            "GROUP BY patient_id, session_id ORDER BY patient_id, session_id"
        ).fetchall(),
    }


def provision_admin_account(
    server,
    database: Path,
    *,
    input_fn=input,
    secret_fn=getpass.getpass,
    transfer_existing_patient_telegram=False,
):
    """Create one ADMIN in an already validated Local Runtime database."""
    username = input_fn("ADMIN username: ").strip()
    if not server.valid_username(username):
        raise PersistentRuntimeError("ADMIN_USERNAME_INVALID")
    try:
        telegram_user_id = int(secret_fn("Verified Telegram user ID: ").strip())
        telegram_chat_id = int(secret_fn("Verified Telegram private chat ID: ").strip())
    except (TypeError, ValueError) as exc:
        raise PersistentRuntimeError("ADMIN_TELEGRAM_IDENTITY_INVALID") from exc
    if telegram_user_id <= 0 or telegram_chat_id == 0:
        raise PersistentRuntimeError("ADMIN_TELEGRAM_IDENTITY_INVALID")
    if (
        telegram_user_id > SQLITE_INTEGER_MAX
        or not SQLITE_INTEGER_MIN <= telegram_chat_id <= SQLITE_INTEGER_MAX
    ):
        raise PersistentRuntimeError("ADMIN_TELEGRAM_IDENTITY_OUT_OF_RANGE")

    password = secret_fn("ADMIN password: ")
    confirmation = secret_fn("Confirm ADMIN password: ")
    if password != confirmation or not server.valid_password(password, username):
        raise PersistentRuntimeError("ADMIN_PASSWORD_INVALID")
    confirmation_phrase = (
        "TRANSFER VERIFIED"
        if transfer_existing_patient_telegram
        else "VERIFIED"
    )
    confirmation_prompt = (
        "Type TRANSFER VERIFIED to move the verified patient Telegram link "
        "to this ADMIN: "
        if transfer_existing_patient_telegram
        else "Type VERIFIED after independently checking the Telegram identity: "
    )
    if input_fn(confirmation_prompt).strip() != confirmation_phrase:
        raise PersistentRuntimeError("ADMIN_TELEGRAM_VERIFICATION_REQUIRED")

    created_at = server.utc_now().isoformat()
    password_hash = server.generate_password_hash(password, method="scrypt")
    try:
        with server.open_database(database) as connection:
            connection.execute("BEGIN IMMEDIATE")
            if connection.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'admin'"
            ).fetchone()[0] != 0:
                raise PersistentRuntimeError("ADMIN_ALREADY_EXISTS")
            if connection.execute(
                "SELECT 1 FROM users WHERE username = ? COLLATE NOCASE",
                (username,),
            ).fetchone():
                raise PersistentRuntimeError("ADMIN_USERNAME_UNAVAILABLE")

            existing_patient_link = None
            preservation_before = None
            counts_before = None
            if transfer_existing_patient_telegram:
                patient_links = connection.execute("""
                    SELECT t.user_id, t.telegram_user_id, t.telegram_chat_id
                    FROM telegram_accounts AS t
                    JOIN users AS u ON u.id = t.user_id
                    WHERE u.role = 'patient' AND u.is_active = 1
                    ORDER BY t.user_id
                """).fetchall()
                if len(patient_links) != 1:
                    raise PersistentRuntimeError(
                        "ACTIVE_PATIENT_TELEGRAM_LINK_COUNT_INVALID"
                    )
                existing_patient_link = patient_links[0]
                if (
                    not secrets.compare_digest(
                        str(existing_patient_link["telegram_user_id"]),
                        str(telegram_user_id),
                    )
                    or not secrets.compare_digest(
                        str(existing_patient_link["telegram_chat_id"]),
                        str(telegram_chat_id),
                    )
                ):
                    raise PersistentRuntimeError(
                        "ADMIN_TELEGRAM_IDENTITY_MISMATCH"
                    )
                preservation_before = _admin_preservation_snapshot(connection)
                counts_before = {
                    table: connection.execute(
                        f"SELECT COUNT(*) FROM {table}"
                    ).fetchone()[0]
                    for table in (
                        "users", "patients", "devices",
                        "measurement_sessions", "measurements",
                        "telegram_accounts", "google_sheets_outbox",
                    )
                }
            elif connection.execute("""
                SELECT 1 FROM telegram_accounts
                WHERE telegram_user_id = ? OR telegram_chat_id = ?
            """, (telegram_user_id, telegram_chat_id)).fetchone():
                raise PersistentRuntimeError("ADMIN_TELEGRAM_IDENTITY_UNAVAILABLE")

            user = connection.execute("""
                INSERT INTO users (
                    username, email, password_hash, role, is_active,
                    created_at, patient_id
                ) VALUES (?, NULL, ?, 'admin', 1, ?, NULL)
            """, (username, password_hash, created_at))
            if transfer_existing_patient_telegram:
                moved = connection.execute("""
                    UPDATE telegram_accounts SET user_id = ?
                    WHERE user_id = ? AND telegram_user_id = ?
                      AND telegram_chat_id = ?
                """, (
                    user.lastrowid,
                    existing_patient_link["user_id"],
                    telegram_user_id,
                    telegram_chat_id,
                ))
                if moved.rowcount != 1:
                    raise PersistentRuntimeError(
                        "ADMIN_TELEGRAM_TRANSFER_FAILED"
                    )

                counts_after = {
                    table: connection.execute(
                        f"SELECT COUNT(*) FROM {table}"
                    ).fetchone()[0]
                    for table in counts_before
                }
                expected_counts = dict(counts_before)
                expected_counts["users"] += 1
                if counts_after != expected_counts:
                    raise PersistentRuntimeError(
                        "ADMIN_TRANSFER_RECORD_COUNTS_CHANGED"
                    )
                if _admin_preservation_snapshot(connection) != preservation_before:
                    raise PersistentRuntimeError(
                        "ADMIN_TRANSFER_OWNERSHIP_CHANGED"
                    )
                transferred = connection.execute("""
                    SELECT u.role, u.patient_id, t.telegram_user_id,
                           t.telegram_chat_id
                    FROM users AS u
                    JOIN telegram_accounts AS t ON t.user_id = u.id
                    WHERE u.id = ?
                """, (user.lastrowid,)).fetchone()
                old_link_count = connection.execute(
                    "SELECT COUNT(*) FROM telegram_accounts WHERE user_id = ?",
                    (existing_patient_link["user_id"],),
                ).fetchone()[0]
                if (
                    transferred is None
                    or transferred["role"] != "admin"
                    or transferred["patient_id"] is not None
                    or transferred["telegram_user_id"] != telegram_user_id
                    or transferred["telegram_chat_id"] != telegram_chat_id
                    or old_link_count != 0
                ):
                    raise PersistentRuntimeError(
                        "ADMIN_TELEGRAM_TRANSFER_VERIFICATION_FAILED"
                    )
            else:
                connection.execute("""
                    INSERT INTO telegram_accounts (
                        user_id, telegram_user_id, telegram_chat_id,
                        telegram_username, verified_at
                    ) VALUES (?, ?, ?, NULL, ?)
                """, (
                    user.lastrowid,
                    telegram_user_id,
                    telegram_chat_id,
                    created_at,
                ))
    except OverflowError as exc:
        raise PersistentRuntimeError(
            "ADMIN_TELEGRAM_IDENTITY_OUT_OF_RANGE"
        ) from exc
    except sqlite3.IntegrityError as exc:
        raise PersistentRuntimeError("ADMIN_PROVISIONING_CONFLICT") from exc
    finally:
        password = None
        confirmation = None

    return "ADMIN_PROVISIONED"


def run(arguments=None):
    options = build_parser().parse_args(arguments)
    if options.transfer_existing_patient_telegram and not options.provision_admin:
        raise PersistentRuntimeError(
            "TELEGRAM_TRANSFER_REQUIRES_ADMIN_PROVISIONING"
        )
    host = lan_support.validate_private_lan_host(options.host)
    device_id = lan_support.validate_device_id(options.device_id)
    database, database_exists = validate_persistent_database_path(options.database)
    if options.provision_admin:
        if not database_exists:
            raise PersistentRuntimeError("ADMIN_PROVISIONING_DATABASE_MISSING")
        verify_runtime_database(database, device_id)
        server = import_server_safely()
        result = provision_admin_account(
            server,
            database,
            transfer_existing_patient_telegram=(
                options.transfer_existing_patient_telegram
            ),
        )
        print(result)
        return
    secrets_config = validate_environment()
    artifact = lan_support.validate_artifact()
    google_sheets = lan_support.validate_google_sheets_options(
        enabled=options.enable_google_sheets,
        credentials_path=options.google_credentials,
        sheet_id=options.google_sheet_id,
    )
    if not database_exists and not google_sheets.enabled:
        raise PersistentRuntimeError("FIRST_RUN_REQUIRES_GOOGLE_SHEETS_BINDING")
    lan_support.ensure_port_available(host, RUNTIME_PORT)
    server = import_server_safely()

    device_api_key = None
    if not database_exists:
        device_api_key = getpass.getpass(
            "Existing ESP32 Device API Key (stored as SHA-256 only): "
        )
        lan_support.validate_device_api_key(device_api_key)
        initialize_new_runtime_database(
            server,
            database,
            device_id,
            device_api_key,
            google_sheets.sheet_id,
        )
        device_api_key = None
    else:
        verify_runtime_database(
            database,
            device_id,
            google_sheets.sheet_id if google_sheets.enabled else None,
        )

    app = create_runtime_app(server, database, artifact, secrets_config)
    verify_runtime_database(
        database,
        device_id,
        google_sheets.sheet_id if google_sheets.enabled else None,
    )
    claim_status = None
    if options.claim_username is not None:
        claim_status = claim_device_owner(
            server,
            app,
            device_id,
            options.claim_username,
        )

    try:
        with lan_support.managed_google_sheets_worker(
            database,
            google_sheets,
        ), managed_telegram_polling(app, options.enable_telegram_polling):
            print("Health Monitor persistent local runtime is ready.")
            print(f"Browser URL: http://{host}:{RUNTIME_PORT}/login")
            print(f"Registration URL: http://{host}:{RUNTIME_PORT}/register")
            print(f"ESP32 server URL: http://{host}:{RUNTIME_PORT}")
            print(f"Persistent database: {database}")
            print("AI mode: trusted_artifact")
            print(
                "Google Sheets sync: "
                + ("enabled" if google_sheets.enabled else "disabled")
            )
            print(
                "Telegram polling: "
                + ("enabled" if options.enable_telegram_polling else "disabled")
            )
            if claim_status is not None:
                print(f"Device ownership: {claim_status}")
            print("Press Ctrl+C once for graceful shutdown; no retry is configured.")
            app.run(
                host=host,
                port=RUNTIME_PORT,
                debug=False,
                use_reloader=False,
                threaded=True,
            )
    finally:
        device_api_key = None


if __name__ == "__main__":
    try:
        run()
    except KeyboardInterrupt:
        print("Health Monitor persistent runtime stopped cleanly.")
    except RuntimeOperationError as error:
        print(
            f"HEALTH_MONITOR_RUNTIME_FAILED: {error.error_type}",
            file=sys.stderr,
        )
        print(
            "HEALTH_MONITOR_DIAGNOSTIC "
            f"stage={error.stage} "
            f"winerror={error.winerror if error.winerror is not None else 'none'} "
            f"errno={error.errno if error.errno is not None else 'none'} "
            "sqlite_code="
            f"{error.sqlite_errorcode if error.sqlite_errorcode is not None else 'none'}",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    except PersistentRuntimeError as error:
        print(
            f"HEALTH_MONITOR_RUNTIME_FAILED: {error}",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    except Exception as error:
        print(
            f"HEALTH_MONITOR_RUNTIME_FAILED: {type(error).__name__}",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
