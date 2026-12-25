"""Provision one test ESP32 device into an explicitly marked staging database."""

import argparse
import hashlib
import os
import secrets
import sqlite3
from pathlib import Path

from server import DB_PATH, utc_now


STAGING_ENVIRONMENT = "staging"
PROJECT_ROOT = Path(__file__).resolve().parent


class ProvisioningError(RuntimeError):
    """A fail-closed staging provisioning validation error."""


def resolve_staging_database(database_path, production_path=DB_PATH):
    """Resolve an existing staging DB while rejecting production aliases."""
    if database_path is None or not str(database_path).strip():
        raise ProvisioningError("An explicit absolute staging database path is required.")

    supplied = Path(database_path)
    if not supplied.is_absolute():
        raise ProvisioningError("The staging database path must be absolute.")
    try:
        resolved = supplied.resolve(strict=True)
    except (FileNotFoundError, OSError) as exc:
        raise ProvisioningError("The staging database must already exist.") from exc
    if not resolved.is_file():
        raise ProvisioningError("The staging database path must identify a file.")

    production = Path(production_path).resolve(strict=False)
    production_name = Path(production_path).name.casefold()
    if (
            supplied.name.casefold() == production_name
            or resolved.name.casefold() == production_name
            or resolved == production
    ):
        raise ProvisioningError("Refusing to provision the production database.")

    # samefile also detects hard-link aliases. resolve(strict=True) above handles
    # symlinks and Windows junctions before this comparison.
    try:
        if production.exists() and os.path.samefile(resolved, production):
            raise ProvisioningError("Refusing to provision a production database alias.")
    except OSError as exc:
        raise ProvisioningError("Could not safely compare the database paths.") from exc
    return resolved


def read_environment_marker(connection):
    marker_table = connection.execute("""
        SELECT 1 FROM sqlite_master
        WHERE type = 'table' AND name = 'environment_metadata'
    """).fetchone()
    if marker_table is None:
        raise ProvisioningError("Database is missing the staging environment marker.")
    marker = connection.execute("""
        SELECT value FROM environment_metadata WHERE key = 'environment'
    """).fetchone()
    if marker is None or marker[0] != STAGING_ENVIRONMENT:
        raise ProvisioningError("Database does not have environment=staging.")


def provision_staging_device(
        device_id,
        database_path,
        api_key_sink,
        *,
        production_path=DB_PATH,
):
    """Provision a device and deliver its one-time API key to a controlled sink."""
    device_id = device_id.strip() if isinstance(device_id, str) else ""
    if not device_id or len(device_id) > 100:
        raise ProvisioningError("Device ID must contain 1 to 100 characters.")
    if not callable(api_key_sink):
        raise ProvisioningError("A controlled API key sink is required.")

    database = resolve_staging_database(database_path, production_path)
    api_key = secrets.token_urlsafe(32)
    api_key_hash = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
    uri = database.as_uri() + "?mode=rw"
    connection = sqlite3.connect(uri, uri=True, timeout=5)
    try:
        connection.execute("PRAGMA foreign_keys = ON")
        # Check before taking a write transaction, then check again while the
        # transaction is held so the marker cannot be swapped between checks.
        read_environment_marker(connection)
        connection.execute("BEGIN IMMEDIATE")
        read_environment_marker(connection)
        connection.execute("""
            INSERT INTO devices (device_id, api_key_hash, is_active, created_at)
            VALUES (?, ?, 1, ?)
        """, (device_id, api_key_hash, utc_now().isoformat()))
        api_key_sink(api_key)
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def resolve_secret_output(output_path):
    if output_path is None or not str(output_path).strip():
        raise ProvisioningError("An explicit API key output path is required.")
    supplied = Path(output_path)
    if not supplied.is_absolute():
        raise ProvisioningError("The API key output path must be absolute.")
    try:
        resolved_parent = supplied.parent.resolve(strict=True)
    except (FileNotFoundError, OSError) as exc:
        raise ProvisioningError("The API key output directory must already exist.") from exc
    resolved = resolved_parent / supplied.name
    try:
        resolved.relative_to(PROJECT_ROOT)
    except ValueError:
        pass
    else:
        raise ProvisioningError("Refusing to write an API key inside the project tree.")
    if resolved.exists():
        raise ProvisioningError("The API key output file already exists.")
    return resolved


class ExclusiveSecretFile:
    """Create one operator-controlled secret file and remove it on failure."""

    def __init__(self, path):
        self.path = resolve_secret_output(path)
        self.file_descriptor = None
        self.completed = False

    def __enter__(self):
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        if hasattr(os, "O_BINARY"):
            flags |= os.O_BINARY
        self.file_descriptor = os.open(self.path, flags, 0o600)
        return self

    def write(self, api_key):
        payload = (api_key + os.linesep).encode("utf-8")
        remaining = memoryview(payload)
        while remaining:
            written = os.write(self.file_descriptor, remaining)
            if not isinstance(written, int) or written <= 0 or written > len(remaining):
                raise OSError("Could not write the complete API key file.")
            remaining = remaining[written:]
        os.fsync(self.file_descriptor)

    def mark_completed(self):
        self.completed = True

    def __exit__(self, exc_type, exc_value, traceback):
        if self.file_descriptor is not None:
            os.close(self.file_descriptor)
            self.file_descriptor = None
        if exc_type is not None or not self.completed:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass


def build_parser():
    parser = argparse.ArgumentParser(
        description="Provision one ESP32 test device into a marked staging database."
    )
    parser.add_argument("--database", required=True, help="Absolute staging SQLite path")
    parser.add_argument("--device-id", required=True, help="Staging-only Device ID")
    parser.add_argument(
        "--api-key-output",
        required=True,
        help="Absolute path for a new operator-only secret file outside the project",
    )
    return parser


def main(argv=None, *, production_path=DB_PATH):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        with ExclusiveSecretFile(args.api_key_output) as secret_file:
            provision_staging_device(
                args.device_id,
                args.database,
                secret_file.write,
                production_path=production_path,
            )
            secret_file.mark_completed()
    except (ProvisioningError, sqlite3.IntegrityError, OSError) as exc:
        parser.error(str(exc))

    print(f"Staging device registered: {args.device_id.strip()}")
    print("The API key was written to the operator-controlled output file.")
    return 0


if __name__ == "__main__":
    main()
