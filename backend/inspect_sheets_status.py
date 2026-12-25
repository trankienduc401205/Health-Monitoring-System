"""Read-only diagnostic report for the Google Sheets SQLite outbox."""

import json
import sqlite3
from pathlib import Path


DATABASE_PATH = Path(__file__).with_name("health_monitor.db").resolve()


def table_schema(connection, table_name):
    row = connection.execute(
        """
        SELECT sql
        FROM sqlite_master
        WHERE type = 'table' AND name = ?
        """,
        (table_name,),
    ).fetchone()
    return row["sql"] if row else None


def main():
    database_uri = f"file:{DATABASE_PATH.as_posix()}?mode=ro"
    connection = sqlite3.connect(database_uri, uri=True, timeout=5)
    connection.row_factory = sqlite3.Row

    try:
        connection.execute("PRAGMA query_only = ON")

        schemas = {
            table_name: table_schema(connection, table_name)
            for table_name in (
                "google_sheets_outbox",
                "sync_leases",
                "measurements",
            )
        }

        report = {
            "database": str(DATABASE_PATH),
            "schemas": schemas,
            "status_counts": {
                "synced": 0,
                "pending": 0,
                "failed": 0,
            },
            "latest_error": None,
            "sync_leases": [],
            "latest_measurements": [],
        }

        if schemas["google_sheets_outbox"]:
            status_rows = connection.execute(
                """
                SELECT status, COUNT(*) AS record_count
                FROM google_sheets_outbox
                GROUP BY status
                ORDER BY status
                """
            ).fetchall()
            for row in status_rows:
                report["status_counts"][row["status"]] = row["record_count"]

            outbox_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(google_sheets_outbox)"
                )
            }
            if "last_error" in outbox_columns:
                latest_error = connection.execute(
                    """
                    SELECT measurement_id, status, attempt_count,
                           next_attempt_at, last_error, created_at, synced_at
                    FROM google_sheets_outbox
                    WHERE last_error IS NOT NULL
                      AND TRIM(last_error) <> ''
                    ORDER BY measurement_id DESC
                    LIMIT 1
                    """
                ).fetchone()
                report["latest_error"] = (
                    dict(latest_error) if latest_error else None
                )

        if schemas["sync_leases"]:
            report["sync_leases"] = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT name, owner_id, expires_at
                    FROM sync_leases
                    ORDER BY name
                    """
                ).fetchall()
            ]

        if schemas["measurements"] and schemas["google_sheets_outbox"]:
            report["latest_measurements"] = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT m.id, m.received_at, m.demo, m.session_id,
                           m.device_id, m.bpm, m.spo2,
                           CASE WHEN o.measurement_id IS NULL THEN 0 ELSE 1 END
                               AS has_outbox,
                           o.status AS outbox_status,
                           o.attempt_count,
                           o.last_error,
                           o.synced_at
                    FROM measurements AS m
                    LEFT JOIN google_sheets_outbox AS o
                      ON o.measurement_id = m.id
                    ORDER BY m.id DESC
                    LIMIT 15
                    """
                ).fetchall()
            ]
        elif schemas["measurements"]:
            report["latest_measurements"] = [
                dict(row)
                for row in connection.execute(
                    """
                    SELECT id, received_at, demo, session_id,
                           device_id, bpm, spo2
                    FROM measurements
                    ORDER BY id DESC
                    LIMIT 15
                    """
                ).fetchall()
            ]

        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        connection.close()


if __name__ == "__main__":
    main()
