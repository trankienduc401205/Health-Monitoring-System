
from pathlib import Path
import joblib
import numpy as np
import pandas as pd

from sklearn.model_selection import train_test_split
from sklearn.preprocessing import StandardScaler
from sklearn.neural_network import MLPClassifier
from sklearn.metrics import (
    accuracy_score,
    f1_score,
    classification_report,
    confusion_matrix,
)

BASE = Path(__file__).parent
DATASET = BASE / "tinyml_synthetic_demo.csv"

LABEL_NAMES = [
    "Normal",
    "High BPM",
    "Low BPM",
    "Low SpO2",
    "Multiple abnormal",
]

# 1. Read synthetic dataset
df = pd.read_csv(DATASET)

required = {"bpm", "spo2", "label", "source"}
if not required.issubset(df.columns):
    raise ValueError("Missing required columns")

if not (df["source"] == "synthetic").all():
    raise ValueError("This training run is synthetic-only")

if df[["bpm", "spo2", "label"]].isna().any().any():
    raise ValueError("Dataset contains missing values")

X = df[["bpm", "spo2"]].to_numpy(dtype=np.float64)
y = df["label"].to_numpy(dtype=int)

if not np.isfinite(X).all():
    raise ValueError("Invalid feature values")

if set(np.unique(y)) != set(range(5)):
    raise ValueError("All five classes are required")

# 2. Split 70% train, 15% validation, 15% test
X_train, X_temp, y_train, y_temp = train_test_split(
    X, y,
    test_size=0.30,
    stratify=y,
    random_state=42,
)

X_val, X_test, y_val, y_test = train_test_split(
    X_temp, y_temp,
    test_size=0.50,
    stratify=y_temp,
    random_state=42,
)

# 3. Normalize using training data only
scaler = StandardScaler()
X_train_scaled = scaler.fit_transform(X_train)
X_val_scaled = scaler.transform(X_val)
X_test_scaled = scaler.transform(X_test)

# 4. Train a small neural network
model = MLPClassifier(
    hidden_layer_sizes=(8, 8),
    activation="relu",
    solver="lbfgs",
    alpha=0.001,
    max_iter=1500,
    random_state=42,
)

print("Training MLP...")
model.fit(X_train_scaled, y_train)

# 5. Validate
val_pred = model.predict(X_val_scaled)

print("\n=== VALIDATION ===")
print("Accuracy:", accuracy_score(y_val, val_pred))
print("Macro F1:", f1_score(
    y_val, val_pred, average="macro"
))

# 6. Evaluate on held-out test set
test_pred = model.predict(X_test_scaled)

print("\n=== TEST RESULTS ===")
print("Accuracy:", accuracy_score(y_test, test_pred))
print("Macro F1:", f1_score(
    y_test, test_pred, average="macro"
))

print("\n=== CLASSIFICATION REPORT ===")
print(classification_report(
    y_test,
    test_pred,
    labels=list(range(5)),
    target_names=LABEL_NAMES,
    zero_division=0,
))

cm = confusion_matrix(
    y_test, test_pred, labels=list(range(5))
)

print("\n=== CONFUSION MATRIX ===")
print(cm)

pd.DataFrame(
    cm,
    index=LABEL_NAMES,
    columns=LABEL_NAMES,
).to_csv(BASE / "confusion_matrix.csv")

# 7. Save model and input normalization
joblib.dump(
    {
        "model": model,
        "scaler": scaler,
        "features": ["bpm", "spo2"],
        "labels": LABEL_NAMES,
        "training_source": "synthetic_demo",
    },
    BASE / "health_mlp_demo.joblib",
)

print("\nModel saved successfully!")
print("File: health_mlp_demo.joblib")
print("Architecture:", [w.shape for w in model.coefs_])
