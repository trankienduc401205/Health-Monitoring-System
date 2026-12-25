"""Back up production SQLite and dry-run the single-user architecture migration.

The source database is opened read-only and is never migrated. The pristine backup
is also never migrated: a second Backup API copy is created in a temporary folder,
and all schema/data transformations run only against that working copy.
"""

import argparse
import hashlib
import json
import sqlite3
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from database_snapshot import (
    PROTECTED_TABLES,
    backup_database,
    capture_snapshot,
    compare_exact_table,
    file_sha256,
)


MIGRATION_ID = "2026_11_single_user_telegram_registration_schema_v3"
EXACTLY_PRESERVED_TABLES = (
    "measurements",
    "measurement_sessions",
    "devices",
    "google_sheets_outbox",
)


def utc_now_text():
    return datetime.now(timezone.utc).isoformat()


def apply_migration_to_copy(database_path):
    """Apply the prepared migration to a disposable copy only."""
    database_path = Path(database_path).resolve()
    connection = sqlite3.connect(database_path, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    converted_accounts = []
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                migration_id TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
        """)
        if connection.execute(
            "SELECT 1 FROM schema_migrations WHERE migration_id = ?", (MIGRATION_ID,)
        ).fetchone():
            raise RuntimeError(f"Migration already applied: {MIGRATION_ID}")

        user_columns = {
            row["name"] for row in connection.execute("PRAGMA table_info(users)")
        }
        if "email" not in user_columns:
            connection.execute("ALTER TABLE users ADD COLUMN email TEXT")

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
            CREATE UNIQUE INDEX IF NOT EXISTS telegram_accounts_chat_unique
            ON telegram_accounts(telegram_chat_id)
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

        legacy_admins = connection.execute("""
            SELECT id, username, created_at
            FROM users WHERE role = 'admin' ORDER BY id
        """).fetchall()
        for admin in legacy_admins:
            patient_code = f"LEGACY-U{admin['id']}"
            if connection.execute(
                "SELECT 1 FROM patients WHERE patient_code = ?", (patient_code,)
            ).fetchone():
                raise RuntimeError(f"Reserved patient code already exists: {patient_code}")
            patient = connection.execute("""
                INSERT INTO patients (patient_code, full_name, created_at)
                VALUES (?, ?, ?)
            """, (patient_code, admin["username"], admin["created_at"]))
            patient_id = patient.lastrowid
            connection.execute("""
                UPDATE users SET role = 'patient', patient_id = ? WHERE id = ?
            """, (patient_id, admin["id"]))
            connection.execute(
                "UPDATE patients SET account_id = ? WHERE id = ?",
                (admin["id"], patient_id),
            )
            converted_accounts.append({
                "user_id": admin["id"],
                "username": admin["username"],
                "patient_id": patient_id,
                "patient_code": patient_code,
            })

        connection.execute(
            "INSERT INTO schema_migrations (migration_id, applied_at) VALUES (?, ?)",
            (MIGRATION_ID, utc_now_text()),
        )
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()
    return converted_accounts


def validate_migration(before, after, converted_accounts):
    exact_tables = {
        table: compare_exact_table(before, after, table)
        for table in EXACTLY_PRESERVED_TABLES
    }

    patients_before = before["tables"]["patients"]
    patients_after = after["tables"]["patients"]
    existing_patient_mismatches = sorted(
        key
        for key, row_hash in patients_before["row_hashes"].items()
        if patients_after["row_hashes"].get(key) != row_hash
    )
    expected_new_patient_keys = {
        json.dumps([account["patient_id"]], separators=(",", ":"))
        for account in converted_accounts
    }
    actual_new_patient_keys = (
        set(patients_after["row_hashes"]) - set(patients_before["row_hashes"])
    )
    removed_patient_keys = (
        set(patients_before["row_hashes"]) - set(patients_after["row_hashes"])
    )
    patient_delta_valid = (
        not existing_patient_mismatches
        and not removed_patient_keys
        and actual_new_patient_keys == expected_new_patient_keys
        and patients_after["count"]
        == patients_before["count"] + len(converted_accounts)
    )

    users_before = before["tables"]["users"]
    users_after = after["tables"]["users"]
    expected_changed_user_keys = {
        json.dumps([account["user_id"]], separators=(",", ":"))
        for account in converted_accounts
    }
    actual_changed_user_keys = {
        key
        for key in set(users_before["row_hashes"]) | set(users_after["row_hashes"])
        if users_before["row_hashes"].get(key) != users_after["row_hashes"].get(key)
    }
    unchanged_user_columns = set(users_before["columns"]) - {"role", "patient_id"}
    unchanged_user_values = all(
        users_before["column_row_hashes"][column]
        == users_after["column_row_hashes"][column]
        for column in unchanged_user_columns
    )
    approved_field_changes = all(
        {
            key
            for key in users_before["column_row_hashes"][column]
            if users_before["column_row_hashes"][column][key]
            != users_after["column_row_hashes"][column][key]
        }
        == expected_changed_user_keys
        for column in ("role", "patient_id")
    )
    email_added = "email" not in users_before["columns"]
    null_hash = hashlib.sha256(b'["null",null]').hexdigest()
    if email_added:
        email_values_valid = (
            set(users_after["column_row_hashes"]["email"])
            == set(users_before["row_hashes"])
            and all(
                value_hash == null_hash
                for value_hash in users_after["column_row_hashes"]["email"].values()
            )
        )
        expected_user_columns = users_before["columns"] + ["email"]
        expected_row_changes = set(users_before["row_hashes"])
    else:
        email_values_valid = (
            users_before["column_row_hashes"]["email"]
            == users_after["column_row_hashes"]["email"]
        )
        expected_user_columns = users_before["columns"]
        expected_row_changes = expected_changed_user_keys
    user_delta_valid = (
        users_before["count"] == users_after["count"]
        and users_after["columns"] == expected_user_columns
        and actual_changed_user_keys == expected_row_changes
        and unchanged_user_values
        and approved_field_changes
        and email_values_valid
    )

    unchanged_sequences = {}
    for table in ("measurements", "measurement_sessions", "users"):
        unchanged_sequences[table] = {
            "before": before["sequences"].get(table),
            "after": after["sequences"].get(table),
            "unchanged": before["sequences"].get(table) == after["sequences"].get(table),
        }
    expected_patient_sequence = (
        before["sequences"].get("patients", 0) + len(converted_accounts)
    )
    patient_sequence_valid = (
        after["sequences"].get("patients") == expected_patient_sequence
    )

    required_new_tables = {
        "schema_migrations",
        "pending_registrations",
        "telegram_accounts",
        "telegram_webhook_updates",
    }
    new_tables_present = required_new_tables.issubset(after["tables"])
    required_pending_columns = {
        "browser_session_hash",
        "otp_digest",
        "otp_expires_at",
        "otp_attempt_count",
        "otp_send_count",
        "otp_used_at",
        "resend_available_at",
        "link_token_expires_at",
        "link_token_used_at",
        "telegram_linked_at",
        "consumed_at",
        "email",
        "verification_channel",
    }
    pending_columns_present = required_pending_columns.issubset(
        set(after["tables"]["pending_registrations"]["columns"])
    )
    required_indexes = {
        "pending_telegram_user_unique",
        "pending_telegram_chat_unique",
        "telegram_accounts_chat_unique",
        "users_email_unique",
        "pending_email_unique",
    }
    index_names = {index["name"] for index in after["indexes"]}
    required_indexes_present = required_indexes.issubset(index_names)
    new_schema_valid = (
        new_tables_present
        and pending_columns_present
        and required_indexes_present
    )
    validation_ok = all(result["unchanged"] for result in exact_tables.values())
    validation_ok = validation_ok and patient_delta_valid
    validation_ok = validation_ok and user_delta_valid
    validation_ok = validation_ok and all(
        item["unchanged"] for item in unchanged_sequences.values()
    )
    validation_ok = validation_ok and patient_sequence_valid
    validation_ok = validation_ok and new_schema_valid
    validation_ok = validation_ok and after["integrity_check"] == "ok"
    validation_ok = validation_ok and not after["foreign_key_violations"]

    return {
        "validation_ok": validation_ok,
        "exactly_preserved_tables": exact_tables,
        "patients": {
            "count_before": patients_before["count"],
            "count_after": patients_after["count"],
            "approved_added_profiles": len(converted_accounts),
            "existing_rows_unchanged": not existing_patient_mismatches,
            "mismatched_existing_keys": existing_patient_mismatches,
            "expected_new_keys": sorted(expected_new_patient_keys),
            "actual_new_keys": sorted(actual_new_patient_keys),
            "removed_keys": sorted(removed_patient_keys),
            "approved_delta_valid": patient_delta_valid,
        },
        "users": {
            "count_before": users_before["count"],
            "count_after": users_after["count"],
            "columns_before": users_before["columns"],
            "columns_after": users_after["columns"],
            "expected_changed_keys": sorted(expected_changed_user_keys),
            "actual_changed_keys": sorted(actual_changed_user_keys),
            "unchanged_original_values": unchanged_user_values,
            "approved_role_and_patient_changes": approved_field_changes,
            "new_email_values_are_null": email_values_valid,
            "approved_delta_valid": user_delta_valid,
        },
        "sequences": {
            **unchanged_sequences,
            "patients": {
                "before": before["sequences"].get("patients"),
                "after": after["sequences"].get("patients"),
                "expected_after": expected_patient_sequence,
                "valid": patient_sequence_valid,
            },
        },
        "new_tables_present": new_tables_present,
        "pending_columns_present": pending_columns_present,
        "required_indexes_present": required_indexes_present,
        "new_schema_valid": new_schema_valid,
        "integrity_check": after["integrity_check"],
        "foreign_key_violations": after["foreign_key_violations"],
    }


def compact_snapshot(snapshot):
    return {
        "database": snapshot["database"],
        "file_size": snapshot["file_size"],
        "file_sha256": snapshot["file_sha256"],
        "user_version": snapshot["user_version"],
        "integrity_check": snapshot["integrity_check"],
        "foreign_key_violations": snapshot["foreign_key_violations"],
        "sequences": snapshot["sequences"],
        "tables": {
            name: {key: value for key, value in table.items() if key != "row_hashes"}
            for name, table in snapshot["tables"].items()
        },
    }


def run_dry_run(source_path, backup_path, report_path):
    source_path = Path(source_path).resolve()
    backup_path = Path(backup_path).resolve()
    report_path = Path(report_path).resolve()
    if len({source_path, backup_path, report_path}) != 3:
        raise ValueError("Source, backup and report paths must all be different")

    backup_database(source_path, backup_path)
    pristine_backup_hash = file_sha256(backup_path)
    backup_before = capture_snapshot(backup_path)
    if backup_before["integrity_check"] != "ok" or backup_before["foreign_key_violations"]:
        raise RuntimeError("Pristine backup failed preflight validation")

    with tempfile.TemporaryDirectory(prefix="health-monitor-user-migration-") as directory:
        working_copy = Path(directory) / "migration-working-copy.db"
        backup_database(backup_path, working_copy)
        before = capture_snapshot(working_copy)
        converted_accounts = apply_migration_to_copy(working_copy)
        after = capture_snapshot(working_copy)
        validation = validate_migration(before, after, converted_accounts)

    backup_hash_after = file_sha256(backup_path)
    backup_unchanged = pristine_backup_hash == backup_hash_after
    validation["pristine_backup_unchanged"] = backup_unchanged
    validation["validation_ok"] = validation["validation_ok"] and backup_unchanged
    report = {
        "mode": "dry-run-only",
        "migration_id": MIGRATION_ID,
        "source_database": str(source_path),
        "pristine_backup": str(backup_path),
        "pristine_backup_sha256": pristine_backup_hash,
        "converted_legacy_admin_accounts": converted_accounts,
        "before": compact_snapshot(before),
        "after": compact_snapshot(after),
        "validation": validation,
        "rollback": {
            "method": "Keep production untouched; retain the pristine Backup API copy.",
            "backup_path": str(backup_path),
            "backup_sha256": pristine_backup_hash,
        },
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(
        json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    if not validation["validation_ok"]:
        raise RuntimeError(f"Dry-run validation failed; inspect {report_path}")
    return report


def parse_arguments():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Required safety acknowledgement; production is still never migrated.",
    )
    return parser.parse_args()


def main():
    args = parse_arguments()
    if not args.dry_run:
        raise SystemExit("Refusing to run without --dry-run")
    report = run_dry_run(args.source, args.backup, args.report)
    print(json.dumps({
        "validation_ok": report["validation"]["validation_ok"],
        "source_database": report["source_database"],
        "pristine_backup": report["pristine_backup"],
        "pristine_backup_sha256": report["pristine_backup_sha256"],
        "report": str(Path(args.report).resolve()),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
