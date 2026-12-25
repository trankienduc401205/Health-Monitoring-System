
from pathlib import Path
import pandas as pd

BASE_DIR = Path(__file__).parent
INPUT_FILE = BASE_DIR / "tinyml_raw.csv"
OUTPUT_FILE = BASE_DIR / "tinyml_labeled_preview.csv"

LABEL_NAMES = {
    0: "Binh thuong",
    1: "Nhip tim cao",
    2: "Nhip tim thap",
    3: "SpO2 thap",
    4: "Nhieu chi so bat thuong",
}

df = pd.read_csv(INPUT_FILE)

required = {"session_id", "bpm", "spo2"}
if not required.issubset(df.columns):
    raise ValueError("Dataset thieu cot bat buoc")

df["bpm"] = pd.to_numeric(df["bpm"], errors="coerce")
df["spo2"] = pd.to_numeric(df["spo2"], errors="coerce")


def classify(row):
    bpm = row["bpm"]
    spo2 = row["spo2"]

    if pd.isna(bpm) or pd.isna(spo2):
        return None

    # Kiem tra gia tri so so bo, khong thay the
    # kiem tra chat luong tin hieu cam bien.
    if not (0 < bpm < 300 and 0 < spo2 <= 100):
        return None

    low_spo2 = spo2 < 95
    high_bpm = bpm > 100
    low_bpm = bpm < 60

    if low_spo2 and (high_bpm or low_bpm):
        return 4
    if low_spo2:
        return 3
    if high_bpm:
        return 1
    if low_bpm:
        return 2
    return 0


df["provisional_label"] = df.apply(
    classify, axis=1
).astype("Int64")

df["quality_review"] = "pending"
df["label_source"] = "threshold_rule_demo"

# Chua dua vao tap train khi chua duoc kiem tra.
df.to_csv(
    OUTPUT_FILE,
    index=False,
    encoding="utf-8-sig"
)

print("=== DATASET SUMMARY ===")
print("Total samples:", len(df))
print("Sessions:", df["session_id"].nunique())

print("\n=== LABEL DISTRIBUTION ===")
counts = df["provisional_label"].value_counts()

for label, name in LABEL_NAMES.items():
    print(f"{label} - {name}: {counts.get(label, 0)}")

print("\nInvalid numeric records:",
      df["provisional_label"].isna().sum())

print("\nPreview saved:", OUTPUT_FILE)
print("Quality review is still pending.")
