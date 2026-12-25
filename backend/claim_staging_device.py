"""Claim one existing staging device without starting Flask or migrating SQLite."""

import argparse
import hashlib
import json
import os
import sqlite3
from pathlib import Path


STAGING_ENVIRONMENT = "staging"
PRODUCTION_DATABASE = Path(__file__).resolve().with_name("health_monitor.db")


class ClaimError(RuntimeError):
    """A fail-closed staging claim validation error."""


def resolve_staging_database(database_path, production_path=PRODUCTION_DATABASE):
    if database_path is None or not str(database_path).strip():
        raise ClaimError("An explicit absolute staging database path is required.")
    supplied = Path(database_path)
    if not supplied.is_absolute():
        raise ClaimError("The staging database path must be absolute.")
    try:
        resolved = supplied.resolve(strict=True)
    except (FileNotFoundError, OSError) as exc:
        raise ClaimError("The staging database must already exist.") from exc
    if not resolved.is_file():
        raise ClaimError("The staging database path must identify a file.")

    production = Path(production_path).resolve(strict=False)
    production_name = Path(production_path).name.casefold()
    if (
            supplied.name.casefold() == production_name
            or resolved.name.casefold() == production_name
            or resolved == production
    ):
        raise ClaimError("Refusing to claim a device in the production database.")
    try:
        if production.exists() and os.path.samefile(resolved, production):
            raise ClaimError("Refusing to claim through a production database alias.")
    except OSError as exc:
        raise ClaimError("Could not safely compare the database paths.") from exc
    return resolved


def schema_fingerprint(connection):
    rows = connection.execute("""
        SELECT type, name, coalesce(sql, '')
        FROM sqlite_master
        WHERE type IN ('table', 'index', 'trigger', 'view')
        ORDER BY type, name
    """).fetchall()
    encoded = json.dumps([tuple(row) for row in rows], separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def api_key_hash_fingerprint(api_key_hash):
    return hashlib.sha256(api_key_hash.encode("utf-8")).hexdigest()


def validate_integrity(connection):
    integrity = [row[0] for row in connection.execute("PRAGMA integrity_check")]
    if integrity != ["ok"]:
        raise ClaimError("SQLite integrity check failed.")
    if connection.execute("PRAGMA foreign_key_check").fetchall():
        raise ClaimError("SQLite foreign key check failed.")


def require_staging_marker(connection):
    marker_table = connection.execute("""
        SELECT 1 FROM sqlite_master
        WHERE type = 'table' AND name = 'environment_metadata'
    """).fetchone()
    if marker_table is None:
        raise ClaimError("Database is missing the staging environment marker.")
    marker = connection.execute("""
        SELECT value FROM environment_metadata WHERE key = 'environment'
    """).fetchone()
    if marker is None or marker[0] != STAGING_ENVIRONMENT:
        raise ClaimError("Database does not have environment=staging.")


def ensure_no_device_update_triggers(connection):
    triggers = connection.execute("""
        SELECT name FROM sqlite_master
        WHERE type = 'trigger' AND tbl_name = 'devices'
    """).fetchall()
    if triggers:
        raise ClaimError("Refusing to claim while devices UPDATE triggers exist.")


def claim_staging_device(
        database_path,
        device_id,
        username,
        *,
        production_path=PRODUCTION_DATABASE,
        expected_user_id=1,
        expected_patient_id=1,
):
    device_id = device_id.strip() if isinstance(device_id, str) else ""
    username = username.strip() if isinstance(username, str) else ""
    if not device_id or len(device_id) > 100:
        raise ClaimError("Device ID must contain 1 to 100 characters.")
    if not username or len(username) > 100:
        raise ClaimError("Username must contain 1 to 100 characters.")

    database = resolve_staging_database(database_path, production_path)
    connection = sqlite3.connect(database.as_uri() + "?mode=rw", uri=True, timeout=5)
    try:
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("BEGIN IMMEDIATE")

        require_staging_marker(connection)
        validate_integrity(connection)
        ensure_no_device_update_triggers(connection)

        users = connection.execute("""
            SELECT id, patient_id, is_active
            FROM users WHERE username = ? COLLATE NOCASE
        """, (username,)).fetchall()
        if len(users) != 1:
            raise ClaimError("The staging user must exist exactly once.")
        user = users[0]
        if (
                user["id"] != expected_user_id
                or not bool(user["is_active"])
                or user["patient_id"] != expected_patient_id
        ):
            raise ClaimError("The staging user identity or status is invalid.")

        patient = connection.execute("""
            SELECT id, account_id FROM patients WHERE id = ?
        """, (user["patient_id"],)).fetchone()
        if patient is None or patient["account_id"] != user["id"]:
            raise ClaimError("The staging patient link is invalid.")

        devices = connection.execute("""
            SELECT device_id, api_key_hash, is_active, owner_user_id
            FROM devices WHERE device_id = ?
        """, (device_id,)).fetchall()
        if len(devices) != 1:
            raise ClaimError("The staging device must exist exactly once.")
        device = devices[0]
        if not bool(device["is_active"]):
            raise ClaimError("The staging device is inactive.")
        if device["owner_user_id"] is not None:
            raise ClaimError("The staging device already has an owner.")

        other_device = connection.execute("""
            SELECT 1 FROM devices WHERE owner_user_id = ? LIMIT 1
        """, (user["id"],)).fetchone()
        if other_device is not None:
            raise ClaimError("The staging user already owns a device.")

        conflicting_session = connection.execute("""
            SELECT 1 FROM measurement_sessions
            WHERE device_id = ? AND status = 'active' AND patient_id != ?
            LIMIT 1
        """, (device_id, user["patient_id"])).fetchone()
        if conflicting_session is not None:
            raise ClaimError("The staging device has a conflicting active session.")

        session_count_before = connection.execute(
            "SELECT COUNT(*) FROM measurement_sessions"
        ).fetchone()[0]
        measurement_count_before = connection.execute(
            "SELECT COUNT(*) FROM measurements"
        ).fetchone()[0]
        if session_count_before != 0 or measurement_count_before != 0:
            raise ClaimError("Staging sessions and measurements must remain empty.")

        schema_before = schema_fingerprint(connection)
        key_hash_before = api_key_hash_fingerprint(device["api_key_hash"])

        cursor = connection.execute("""
            UPDATE devices
            SET owner_user_id = ?
            WHERE device_id = ?
              AND owner_user_id IS NULL
              AND is_active = 1
        """, (user["id"], device_id))
        if cursor.rowcount != 1:
            raise ClaimError("Conditional staging device claim did not update one row.")

        claimed = connection.execute("""
            SELECT api_key_hash, is_active, owner_user_id
            FROM devices WHERE device_id = ?
        """, (device_id,)).fetchone()
        if (
                claimed is None
                or claimed["owner_user_id"] != user["id"]
                or not bool(claimed["is_active"])
        ):
            raise ClaimError("Staging device ownership verification failed.")
        if api_key_hash_fingerprint(claimed["api_key_hash"]) != key_hash_before:
            raise ClaimError("The Device API key hash changed during claim.")
        if schema_fingerprint(connection) != schema_before:
            raise ClaimError("The SQLite schema changed during claim.")

        session_count_after = connection.execute(
            "SELECT COUNT(*) FROM measurement_sessions"
        ).fetchone()[0]
        measurement_count_after = connection.execute(
            "SELECT COUNT(*) FROM measurements"
        ).fetchone()[0]
        if (
                session_count_after != session_count_before
                or measurement_count_after != measurement_count_before
        ):
            raise ClaimError("Measurement data changed during claim.")
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise ClaimError("Foreign key verification failed after claim.")

        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()


def build_parser():
    parser = argparse.ArgumentParser(
        description="Claim one existing Device in a marked staging database."
    )
    parser.add_argument("--database", required=True, help="Absolute staging SQLite path")
    parser.add_argument("--device-id", required=True, help="Existing staging Device ID")
    parser.add_argument("--username", required=True, help="Existing staging username")
    return parser


def main(argv=None, *, production_path=PRODUCTION_DATABASE):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        claim_staging_device(
            args.database,
            args.device_id,
            args.username,
            production_path=production_path,
        )
    except (ClaimError, sqlite3.Error, OSError) as exc:
        parser.error(str(exc))
    print("Staging device ownership claimed.")
    return 0


if __name__ == "__main__":
    main()
