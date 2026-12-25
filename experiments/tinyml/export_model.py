
from pathlib import Path
import joblib
import numpy as np

BASE = Path(__file__).parent
MODEL_FILE = BASE / "health_mlp_demo.joblib"
OUTPUT = BASE / "model_weights.h"

# Only load our own trusted training artifact.
saved = joblib.load(MODEL_FILE)
model = saved["model"]
scaler = saved["scaler"]

expected_shapes = [(2, 8), (8, 8), (8, 5)]
actual_shapes = [w.shape for w in model.coefs_]

if actual_shapes != expected_shapes:
    raise ValueError(f"Unexpected architecture: {actual_shapes}")

if model.activation != "relu":
    raise ValueError("Expected ReLU hidden layers")

if model.out_activation_ != "softmax":
    raise ValueError("Expected Softmax output")

if list(model.classes_) != [0, 1, 2, 3, 4]:
    raise ValueError("Unexpected class order")


def to_float(value):
    value = np.float32(value)
    return f"{float(value):.9e}f"


def export_vector(name, values):
    values = np.asarray(values)
    items = ", ".join(to_float(v) for v in values)

    return (
        f"static const float {name}[{len(values)}] = "
        f"{{{items}}};\n\n"
    )


def export_matrix(name, matrix):
    matrix = np.asarray(matrix)
    rows, cols = matrix.shape

    lines = []
    for row in matrix:
        items = ", ".join(to_float(v) for v in row)
        lines.append("    {" + items + "}")

    return (
        f"static const float {name}[{rows}][{cols}] = {{\n"
        + ",\n".join(lines)
        + "\n};\n\n"
    )


parts = [
    "#pragma once\n\n",
    "// Synthetic demo TinyML model.\n",
    "// Inputs: BPM, SpO2 (in this exact order).\n",
    "// Labels: 0=Normal, 1=High BPM, 2=Low BPM,\n",
    "//         3=Low SpO2, 4=Multiple abnormal.\n\n",
]

parts.append(export_vector("MODEL_MEAN", scaler.mean_))
parts.append(export_vector("MODEL_SCALE", scaler.scale_))

for i, (weights, bias) in enumerate(
    zip(model.coefs_, model.intercepts_), start=1
):
    parts.append(export_matrix(f"W{i}", weights))
    parts.append(export_vector(f"B{i}", bias))

OUTPUT.write_text("".join(parts), encoding="utf-8")

print("=== MODEL EXPORT ===")
print("Architecture:", actual_shapes)
print("Labels:", list(model.classes_))
print("Export successful!")
print("Saved:", OUTPUT)
