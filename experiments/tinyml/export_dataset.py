
from pathlib import Path
import sqlite3
import pandas as pd

DB_PATH = Path(
    r"D:\DA CHUYEN NGANH\esp32-http-test"
    r"\esp32-http-test\health_monitor.db"
)

OUTPUT = Path(__file__).parent / "tinyml_raw.csv"

if not DB_PATH.is_file():
    raise FileNotFoundError(
        f"Khong tim thay database: {DB_PATH}"
    )

# Mo SQLite o che do chi doc
db_uri = DB_PATH.resolve().as_uri() + "?mode=ro"

with sqlite3.connect(db_uri, uri=True) as conn:
    df = pd.read_sql_query(
        """
        SELECT
            session_id,
            received_at,
            bpm,
            spo2
        FROM measurements
        WHERE demo = 0
          AND session_id IS NOT NULL
        ORDER BY id
        """,
        conn
    )

df["source"] = "MAX30102"
df["signal_valid"] = ""
df["label"] = ""

df.to_csv(
    OUTPUT,
    index=False,
    encoding="utf-8-sig"
)

print("Export thanh cong!")
print("Tong so ban ghi:", len(df))
print("File:", OUTPUT)
print(df.head())
