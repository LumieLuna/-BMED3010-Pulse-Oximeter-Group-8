# BMED3010 — Helmet-Mounted Forehead Pulse Oximeter (Group 8)

A hands-free, helmet-mounted wearable pulse oximeter designed for underground mining safety. It measures **Heart Rate (BPM)** and **Blood Oxygen Saturation (SpO2 %)** from the forehead via reflectance PPG, streams telemetry over Bluetooth LE to a live supervisor web dashboard (`MINER/VITALS`), and displays real-time vitals and hypoxia alerts on a front-mounted monochrome OLED.

---

## System Architecture

```text
[Helmet Unit]                                 [Supervisor PC]
MAX30102 + Onboard IMU                        web/server.py (FastAPI + dsp.py)
  └─► Seeed XIAO nRF52840 Sense Plus ──BLE──►   ├─► Live Web Dashboard (http://localhost:8000)
        ▲                                       ├─► CSV Session Logger (logs/ppg_log_*.csv)
        └────────── BLE UART RX (O,bpm,spo2) ───┘
        └─► 2.42" SSD1309 OLED (128x64)
```

---

## Repository Structure

| Path | Description |
| :--- | :--- |
| `firmware/ppg_logger/ppg_logger.ino` | Arduino firmware for Seeed XIAO nRF52840 Sense Plus (reads MAX30102 at ~104 Hz and onboard IMU at ~10 Hz; streams over BLE UART). |
| `firmware/ppg_logger/oled_ui.h` | Non-blocking SSD1309 128×64 OLED driver displaying BPM, SpO2, and tiered oxygen alerts (`O2: NORMAL` to `DANGER: CRITICAL`). |
| `web/server.py` | FastAPI backend receiving BLE telemetry, running real-time DSP, broadcasting WebSockets, and sending display updates back to the helmet. |
| `web/dsp.py` | Real-time signal processing pipeline: adaptive sampling-rate estimator (`FsEstimator`), causal 2nd-order Butterworth bandpass (0.3–8.0 Hz), Savitzky-Golay display smoothing, Elgendi peak detector + beat tracker, and 3-layer motion/saturation rejection. |
| `web/static/` | Browser frontend (`index.html`, `style.css`, JS, local fonts) for the `MINER/VITALS` live dashboard. |
| `tools/ppg_capture.py` | Standalone CLI logger for recording raw BLE telemetry to CSV. |
| `tools/ppg_view.py` | Offline analysis and plotting tool for inspecting recorded CSV sessions. |
| `tools/make_demo_logs.py` | Generates synthetic test logs (`contact_on`, `contact_off`, `motion`, `with_loss`) for hardware-free testing. |
| `web/test_oled.py` & `web/test_browser.py` | Automated tests verifying OLED packet formatting, SpO2 alert tiers, and dashboard UI states. |

---

## Quick Start (Python Backend & Dashboard)

### 1. Setup Environment
```bash
python -m venv .venv

# Windows PowerShell:
.venv\Scripts\Activate.ps1

# macOS / Linux:
source .venv/bin/activate

pip install -r requirements.txt
```

### 2. Run Without Hardware (Replay Mode)
Verify the full DSP pipeline and web dashboard using synthetic demo data:
```bash
python tools/make_demo_logs.py
python web/server.py --replay logs/demo_contact_on.csv --loop
```
Open **`http://localhost:8000`** in Chrome. *(To test motion artifact rejection, replay `logs/demo_motion.csv --loop`.)*

### 3. Run Live With Helmet Hardware
1. Power on the helmet (Bluetooth must be enabled on the PC; no OS pairing required).
2. Start the server:
   ```bash
   python web/server.py
   ```
3. Open **`http://localhost:8000`** in Chrome. Sessions are automatically saved to `logs/ppg_log_YYYYMMDD_HHMMSS.csv`.

---

## Firmware Setup (Arduino IDE)

1. **Board:** Install **Seeed nRF52 Boards** (not mbed-enabled) and select **Seeed XIAO nRF52840 Sense**.
2. **Libraries:** Install `SparkFun MAX3010x Pulse and Proximity Sensor Library`, `Seeed Arduino LSM6DS3`, and `U8g2`.
3. **I2C Wiring (Shared Bus):** Both the MAX30102 (`0x57`) and SSD1309 OLED (`0x3C`) connect in parallel to `3V3`, `GND`, `D4` (SDA), and `D5` (SCL).
4. Open `firmware/ppg_logger/ppg_logger.ino` (keeping `oled_ui.h` in the same folder) and click **Upload**.

---

## Running Automated Tests

```bash
python web/test_oled.py
python web/test_browser.py
```

---

## Calibration & Validation Summary

* **Heart Rate (n = 30 trials, 10 subjects):** R² = 0.9965, MAE = 0.83 BPM, RMSE = 1.05 BPM
* **SpO2 Calibration:** Empirical forehead fit `SpO2 = 99.66 - 2.75R` (R² = 0.49 across 96%–100% reference range)
