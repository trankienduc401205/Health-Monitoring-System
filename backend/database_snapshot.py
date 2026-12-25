"""Consistent SQLite backups and logical data snapshots for migrations."""

import hashlib
import json
import re
import sqlite3
from pathlib import Path


IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
PROTECTED_TABLES = (
    "measurements",
    "measurement_sessions",
    "devices",
    "patients",
    "google_sheets_outbox",
)


def _identifier(value):
    if not IDENTIFIER.fullmatch(value):
        raise ValueError(f"Unsafe SQLite identifier: {value!r}")
    return f'"{value}"'


def file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def open_read_only(path):
    """Open the current SQLite state, including WAL content, without immutable mode."""
    uri = Path(path).resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True, timeout=30)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


def backup_database(source_path, destination_path):
    """Create a transactionally consistent backup with sqlite3_backup()."""
    source_path = Path(source_path).resolve()
    destination_path = Path(destination_path).resolve()
    if source_path == destination_path:
        raise ValueError("Source and backup paths must be different")
    if not source_path.is_file():
        raise FileNotFoundError(source_path)
    if destination_path.exists():
        raise FileExistsError(destination_path)

    destination_path.parent.mkdir(parents=True, exist_ok=True)
    source = open_read_only(source_path)
    destination = None
    try:
        destination = sqlite3.connect(destination_path, timeout=30)
        source.backup(destination, pages=256, sleep=0.05)
        destination.execute("PRAGMA foreign_keys = ON")
        integrity = destination.execute("PRAGMA integrity_check").fetchone()[0]
        violations = destination.execute("PRAGMA foreign_key_check").fetchall()
        if integrity != "ok" or violations:
            raise RuntimeError(
                f"Backup validation failed: integrity={integrity}, "
                f"foreign_key_violations={len(violations)}"
            )
    except BaseException:
        if destination is not None:
            destination.close()
            destination = None
        if destination_path.exists():
            destination_path.unlink()
        raise
    finally:
        if destination is not None:
            destination.close()
        source.close()

    return destination_path


def _encoded_value(value):
    if value is None:
        return ["null", None]
    if isinstance(value, bytes):
        return ["blob", value.hex()]
    if isinstance(value, float):
        return ["real", value.hex()]
    if isinstance(value, int):
        return ["integer", str(value)]
    return ["text", str(value)]


def _row_digest(columns, row):
    payload = [[column, _encoded_value(row[column])] for column in columns]
    canonical = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _table_snapshot(connection, table):
    quoted_table = _identifier(table)
    info = connection.execute(f"PRAGMA table_info({quoted_table})").fetchall()
    if not info:
        raise RuntimeError(f"Required table is missing: {table}")
    columns = [row["name"] for row in info]
    primary_key = [
        row["name"] for row in sorted(info, key=lambda item: item["pk"]) if row["pk"]
    ]
    order_columns = primary_key or ["rowid"]
    select_columns = ", ".join(_identifier(column) for column in columns)
    order_clause = ", ".join(_identifier(column) for column in order_columns)
    rows = connection.execute(
        f"SELECT {select_columns} FROM {quoted_table} ORDER BY {order_clause}"
    ).fetchall()

    table_digest = hashlib.sha256()
    row_hashes = {}
    column_row_hashes = {column: {} for column in columns}
    for position, row in enumerate(rows):
        row_hash = _row_digest(columns, row)
        key_values = [row[column] for column in primary_key]
        key = json.dumps(key_values if primary_key else [position], separators=(",", ":"))
        row_hashes[key] = row_hash
        for column in columns:
            encoded = json.dumps(
                _encoded_value(row[column]), ensure_ascii=False, separators=(",", ":")
            )
            column_row_hashes[column][key] = hashlib.sha256(
                encoded.encode("utf-8")
            ).hexdigest()
        table_digest.update(key.encode("utf-8"))
        table_digest.update(b"\0")
        table_digest.update(row_hash.encode("ascii"))
        table_digest.update(b"\n")

    schema_row = connection.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)
    ).fetchone()
    schema_sql = schema_row["sql"] if schema_row else None
    return {
        "count": len(rows),
        "columns": columns,
        "primary_key": primary_key,
        "minimum_key": [rows[0][column] for column in primary_key] if rows and primary_key else None,
        "maximum_key": [rows[-1][column] for column in primary_key] if rows and primary_key else None,
        "data_sha256": table_digest.hexdigest(),
        "schema_sha256": hashlib.sha256((schema_sql or "").encode("utf-8")).hexdigest(),
        "row_hashes": row_hashes,
        "column_row_hashes": column_row_hashes,
    }


def capture_snapshot(path, tables=None):
    path = Path(path).resolve()
    connection = open_read_only(path)
    try:
        available_tables = [
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master "
                "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
            )
        ]
        selected_tables = list(tables) if tables is not None else available_tables
        table_snapshots = {
            table: _table_snapshot(connection, table) for table in selected_tables
        }
        sequence_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sqlite_sequence'"
        ).fetchone()
        sequences = {}
        if sequence_exists:
            sequences = {
                row["name"]: row["seq"]
                for row in connection.execute("SELECT name, seq FROM sqlite_sequence ORDER BY name")
            }
        indexes = [
            {"name": row["name"], "table": row["tbl_name"], "sql": row["sql"]}
            for row in connection.execute(
                "SELECT name, tbl_name, sql FROM sqlite_master "
                "WHERE type='index' AND sql IS NOT NULL ORDER BY name"
            )
        ]
        foreign_key_violations = [
            list(row) for row in connection.execute("PRAGMA foreign_key_check")
        ]
        return {
            "database": str(path),
            "file_size": path.stat().st_size,
            "file_sha256": file_sha256(path),
            "user_version": connection.execute("PRAGMA user_version").fetchone()[0],
            "integrity_check": connection.execute("PRAGMA integrity_check").fetchone()[0],
            "foreign_key_violations": foreign_key_violations,
            "sequences": sequences,
            "indexes": indexes,
            "tables": table_snapshots,
        }
    finally:
        connection.close()


def compare_exact_table(before, after, table):
    left = before["tables"][table]
    right = after["tables"][table]
    mismatched_keys = sorted(
        key
        for key in set(left["row_hashes"]) | set(right["row_hashes"])
        if left["row_hashes"].get(key) != right["row_hashes"].get(key)
    )
    return {
        "unchanged": (
            left["count"] == right["count"]
            and left["columns"] == right["columns"]
            and left["schema_sha256"] == right["schema_sha256"]
            and left["data_sha256"] == right["data_sha256"]
        ),
        "count_before": left["count"],
        "count_after": right["count"],
        "data_sha256_before": left["data_sha256"],
        "data_sha256_after": right["data_sha256"],
        "mismatched_keys": mismatched_keys,
    }
