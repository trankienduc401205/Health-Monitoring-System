
from pathlib import Path
import numpy as np
import pandas as pd

# ==========================
# CONFIGURATION
# ==========================

OUTPUT = Path(__file__).parent / "tinyml_synthetic_demo.csv"

SAMPLES_PER_CLASS = 200

rng = np.random.default_rng(42)

# Generate random values with one decimal place
def random_value(low, high):
    return rng.integers(low, high + 1) / 10.0


# ==========================
# LABEL CLASSIFICATION
# ==========================

def assign_label(bpm, spo2):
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


# ==========================
# GENERATE SYNTHETIC DATA
# ==========================

rows = []

for label in range(5):
    for i in range(SAMPLES_PER_CLASS):

        if label == 0:
            # Normal
            bpm = random_value(600, 1000)
            spo2 = random_value(950, 1000)

        elif label == 1:
            # High heart rate
            bpm = random_value(1001, 1300)
            spo2 = random_value(950, 1000)

        elif label == 2:
            # Low heart rate
            bpm = random_value(500, 599)
            spo2 = random_value(950, 1000)

        elif label == 3:
            # Low SpO2
            bpm = random_value(600, 1000)
            spo2 = random_value(900, 949)

        else:
            # Multiple abnormal indicators
            if i % 2 == 0:
                bpm = random_value(1001, 1300)
            else:
                bpm = random_value(500, 599)

            spo2 = random_value(900, 949)

        # Verify the generated label
        assert assign_label(bpm, spo2) == label

        rows.append({
            "bpm": bpm,
            "spo2": spo2,
            "label": label,
            "source": "synthetic",
            "label_source": "threshold_rule_demo"
        })


# ==========================
# SAVE CSV
# ==========================

df = pd.DataFrame(rows)

# Shuffle dataset reproducibly
df = df.sample(
    frac=1,
    random_state=42
).reset_index(drop=True)

df.to_csv(
    OUTPUT,
    index=False,
    encoding="utf-8-sig"
)


# ==========================
# REPORT
# ==========================

print("=== SYNTHETIC DATASET ===")
print("Total samples:", len(df))

print("\n=== LABEL DISTRIBUTION ===")
print(df["label"].value_counts().sort_index())

print("\n=== FIRST 5 SAMPLES ===")
print(df.head())

print("\nSaved to:", OUTPUT)
print("WARNING: Synthetic demo data only.")
