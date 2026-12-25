"""Apply and verify the Stage 2B.1 ownership migration.

This script requires an already verified SQLite backup and explicit hashes for
both files. It never assigns a device owner and never restores data
automatically after an error.
"""

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

from server import initialize_database


TABLES = (
    "measurements",
    "measurement_sessions",
    "users",
    "patients",
    "devices",
    "google_sheets_outbox",
    "sync_leases",
)
EXPECTED_COUNTS = {
    "measurements": 172,
    "measurement_sessions": 23,
    "users": 4,
    "patients": 4,
    "devices": 1,
    "google_sheets_outbox": 130,
    "sync_leases": 1,
}


def file_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def open_read_only(path):
    return sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)


def snapshot(path):
    connection = open_read_only(path)
    try:
        result = {}
        for table in TABLES:
            columns = [
                row[1] for row in connection.execute(f"PRAGMA table_info({table})")
            ]
            rows = connection.execute(
                f"SELECT {','.join(columns)} FROM {table} ORDER BY rowid"
            ).fetchall()
            result[table] = {
                "columns": columns,
                "rows": rows,
                "count": len(rows),
            }
        result["integrity"] = connection.execute(
            "PRAGMA integrity_check"
        ).fetchone()[0]
        result["foreign_key_violations"] = len(
            connection.execute("PRAGMA foreign_key_check").fetchall()
        )
        return result
    finally:
        connection.close()


def counts_from(snapshot_data):
    return {table: snapshot_data[table]["count"] for table in TABLES}


def legacy_rows_unchanged(before, after):
    for table in TABLES:
        original_columns = before[table]["columns"]
        after_indexes = [
            after[table]["columns"].index(column) for column in original_columns
        ]
        projected_rows = [
            tuple(row[index] for index in after_indexes)
            for row in after[table]["rows"]
        ]
        if before[table]["rows"] != projected_rows:
            return False
    return True


def validate_preflight(label, state):
    if state["integrity"] != "ok":
        raise RuntimeError(f"{label}: integrity_check failed")
    if state["foreign_key_violations"] != 0:
        raise RuntimeError(f"{label}: foreign-key violations found")
    if counts_from(state) != EXPECTED_COUNTS:
        raise RuntimeError(f"{label}: record counts changed")


def index_details(connection, table):
    return {
        row[1]: {"unique": bool(row[2]), "partial": bool(row[4])}
        for row in connection.execute(f"PRAGMA index_list({table})")
    }


def parse_arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--expected-database-sha256", required=True)
    parser.add_argument("--expected-backup-sha256", required=True)
    parser.add_argument(
        "--apply",
        action="store_true",
        help="Required acknowledgement that the selected database may be migrated.",
    )
    return parser.parse_args()


def main():
    args = parse_arguments()
    database = args.database.resolve()
    backup = args.backup.resolve()

    if not args.apply:
        raise RuntimeError("Migration not applied: pass --apply after approval")
    if database == backup:
        raise RuntimeError("Database and backup paths must be different")
    if not database.is_file() or not backup.is_file():
        raise RuntimeError("Database or verified backup is missing")

    database_hash_before = file_sha256(database)
    backup_hash = file_sha256(backup)
    if database_hash_before.lower() != args.expected_database_sha256.lower():
        raise RuntimeError("Database hash changed since preflight")
    if backup_hash.lower() != args.expected_backup_sha256.lower():
        raise RuntimeError("Backup hash changed since preflight")

    before = snapshot(database)
    backup_state = snapshot(backup)
    validate_preflight("database", before)
    validate_preflight("backup", backup_state)

    # initialize_database wraps all schema changes in one SQLite transaction.
    # On an exception it rolls back and this script stops without a repair retry.
    initialize_database(database)

    after = snapshot(database)
    connection = open_read_only(database)
    try:
        device_columns = [
            row[1] for row in connection.execute("PRAGMA table_info(devices)")
        ]
        device_indexes = index_details(connection, "devices")
        session_indexes = index_details(connection, "measurement_sessions")

        # These are intentionally ordinary SQL COUNT(*) expressions. There is
        # no backslash before the asterisk in either statement.
        non_null_owner_count = connection.execute(
            "SELECT COUNT(*) FROM devices WHERE owner_user_id IS NOT NULL"
        ).fetchone()[0]
        legacy_session_index_count = connection.execute(
            """
            SELECT COUNT(*) FROM sqlite_master
            WHERE type = 'index' AND name = 'one_active_measurement_session'
            """
        ).fetchone()[0]

        owner_index_row = connection.execute(
            """
            SELECT sql FROM sqlite_master
            WHERE type = 'index' AND name = 'devices_owner_user_id_unique'
            """
        ).fetchone()
        session_index_row = connection.execute(
            """
            SELECT sql FROM sqlite_master
            WHERE type = 'index'
              AND name = 'one_active_measurement_session_per_device'
            """
        ).fetchone()
    finally:
        connection.close()

    owner_index = device_indexes.get("devices_owner_user_id_unique")
    session_index = session_indexes.get(
        "one_active_measurement_session_per_device"
    )
    rows_unchanged = legacy_rows_unchanged(before, after)
    counts_after = counts_from(after)
    validation_ok = all((
        after["integrity"] == "ok",
        after["foreign_key_violations"] == 0,
        counts_after == EXPECTED_COUNTS,
        rows_unchanged,
        "owner_user_id" in device_columns,
        owner_index == {"unique": True, "partial": True},
        session_index == {"unique": True, "partial": True},
        owner_index_row is not None,
        session_index_row is not None,
        legacy_session_index_count == 0,
        non_null_owner_count == 0,
    ))

    report = {
        "migration_applied": True,
        "post_validation_ok": validation_ok,
        "database": str(database),
        "verified_backup": str(backup),
        "database_sha256_before": database_hash_before,
        "database_sha256_after": file_sha256(database),
        "integrity": after["integrity"],
        "foreign_key_violations": after["foreign_key_violations"],
        "counts_before": counts_from(before),
        "counts_after": counts_after,
        "all_legacy_rows_unchanged": rows_unchanged,
        "device_columns": device_columns,
        "device_indexes": device_indexes,
        "session_indexes": session_indexes,
        "legacy_global_session_index_remaining": legacy_session_index_count,
        "devices_with_non_null_owner": non_null_owner_count,
    }
    print(json.dumps(report, indent=2))

    if not validation_ok:
        raise RuntimeError(
            "Post-migration validation failed; no automatic repair was attempted"
        )


if __name__ == "__main__":
    main()
