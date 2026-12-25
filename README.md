# IoT Health Monitoring System

An end-to-end embedded IoT system for real-time vital signs monitoring (**Heart Rate / BPM** and **Blood Oxygen Saturation / SpO2**). The project integrates an **ESP32-C3** wearable node with an **LVGL** display interface, a **Flask** backend over LAN with SQLite storage, and a **Machine Learning** trend-classification pipeline.

---

## Key Features

- **Real-Time Vital Signs Acquisition:** Samples PPG signals from the **MAX30102** optical sensor over I2C to compute heart rate (BPM) and SpO2.
- **Embedded GUI (LVGL 8):** Renders live vital signs, connection status, and alerts on an **ST7789** TFT display, designed with SquareLine Studio.
- **LAN Telemetry & Runtime Backend:** Streams sensor readings over Wi-Fi to a local **Flask** server (default port `8014`) with SQLite persistence and optional Email OTP / Telegram staging alerts.
- **ML Trend Classification:** Evaluates physiological trends using a pre-trained, SHA-256-verified model artifact (`health_monitor_trends_v2.joblib`).
- **TinyML Exploration:** Includes standalone TinyML experiments in `experiments/tinyml/` separate from the main firmware.

---

## System Architecture

```text
[MAX30102 Sensor] --(I2C)--> [ESP32-C3] --(SPI)--> [ST7789 TFT (LVGL 8)]
                                 |
                         (Wi-Fi / HTTP LAN)
                                 v
                  [Flask Backend (Port 8014)]
                       /               \
          [SQLite Runtime]     [ML Trend Classifier]

```

---

## Repository Structure

```text
.
├── backend/        # Flask LAN demo, SQLite runtime, AI trend pipeline, and pytest suite
├── data/           # Verified ML model artifact (health_monitor_trends_v2.joblib)
├── design/         # SquareLine Studio 1.6.2 LCD UI export (reference assets)
├── docs/           # Architecture notes and repository documentation
├── experiments/    # Standalone TinyML research experiments
├── firmware/       # ESP32-C3 Arduino firmware (MAX30102, LVGL 8 UI, Wi-Fi client)
├── hardware/       # Schematics and hardware design files
└── README.md

```

---

## Hardware Setup

### Components

* **MCU:** ESP32-C3
* **Sensor:** MAX30102 Pulse Oximeter & Heart-Rate Sensor
* **Display:** ST7789 TFT LCD (SPI)

### Pinout Reference

| Peripheral | Interface | Signal | ESP32-C3 Pin |
| --- | --- | --- | --- |
| **MAX30102** | I2C | SDA / SCL | `GPIO0` / `GPIO1` |
| **ST7789** | SPI | RST / DC | `GPIO2` / `GPIO3` |
| **ST7789** | SPI | SCLK / MOSI / CS | `GPIO4` / `GPIO6` / `GPIO7` |

---

## Getting Started

### 1. Backend Setup (LAN Mode)

```bash
cd backend
python -m venv .venv
# Windows
.venv\Scripts\activate
# Linux / macOS
# source .venv/bin/activate

pip install -r requirements.txt

```

* **Quick LAN Demo:** Run `backend/local_lan_device_demo.py`
* **Full Local Runtime (SQLite):** Run `backend/local_health_monitor_runtime.py`
* **Default Port:** `8014`

Configure your machine's LAN IPv4 address, Device ID, and API key before connecting the ESP32-C3. For Windows launcher configuration and staging integrations, refer to `Start-HealthMonitor.example.ps1`, `backend/STAGING_EMAIL_OTP.md`, and `backend/STAGING_TELEGRAM.md`.

### 2. Firmware & LCD UI Assets

* The main ESP32-C3 firmware is located in `firmware/`. Update your Wi-Fi credentials and backend LAN IP address before flashing.
* `design/lcd-squareline-export/` stores the original 12 exported files from **SquareLine Studio 1.6.2** (`Health_Monitor_LCD`) for reference.
> **Note:** The exported `ui_img_*.c` files use LVGL 9 image descriptors, whereas the active firmware in `firmware/mophong/src/ui/` targets the **LVGL 8** API. Do not overwrite the firmware image files directly with the raw export.



---

## Machine Learning & Data Privacy

* **Inference Pipeline:** `backend/ai_trends.py` defines feature extraction and trend classification; `backend/ai_trend_artifact.py` validates the SHA-256 hash and metadata of `data/health_monitor_trends_v2.joblib` before loading.
* **Training Notebook:** `backend/notebooks/health_monitor_ai_v2_colab.ipynb`
* **Data Privacy:** Raw real-world measurement datasets (`.csv`) are excluded from this repository for privacy reasons.

---

## Testing

Run the backend test suite from the `backend/` directory:

```bash
cd backend
python -m pytest tests

```

```

```
