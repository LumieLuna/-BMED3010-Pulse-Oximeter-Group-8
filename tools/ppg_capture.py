"""
PPG Logger - BLE capture tool (Windows / macOS / Linux)

Setup (once, from the PPG folder):
    pip install -r requirements.txt

Run:
    python tools\\ppg_capture.py

Connects to the XIAO running ppg_logger.ino ("PPG-Logger"), prints a status line
once per second and saves everything to  logs\\ppg_log_YYYYMMDD_HHMMSS.csv
Reconnects automatically. Press Ctrl+C to stop (the CSV is closed cleanly).

Lines expected from the firmware:
    count,t_us,ir,red            PPG sample (about 100 per second)
    A,count,ax_mg,ay_mg,az_mg    accelerometer (about 10 per second, optional)

CSV columns:
    pc_time,count,t_us,ir,red,ax_mg,ay_mg,az_mg
    ax/ay/az hold the LATEST accelerometer value (blank until the first one arrives).

Lost samples are counted from gaps in "count". The firmware keeps counting while the
PC is disconnected, so samples missed during a reconnect also show up as lost.
If "count" goes backwards, the board was reset: that is not counted as loss.
"""

import asyncio
import csv
import os
import time
from collections import deque
from datetime import datetime

from bleak import BleakClient, BleakScanner

from ppg_parse import LineParser     # same folder (tools\); strict line validation shared with web\server.py

DEVICE_NAME = "PPG-Logger"
UART_SERVICE = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"  # Nordic UART service
UART_TX_CHAR = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"  # Nordic UART: XIAO -> PC (notify)

NO_DATA_WARNING_S = 3.0
NO_CONTACT_IR = 20000        # IR DC below this -> probably no contact (heuristic, 18-bit ADC)
ADC_MAX = 262143            # 18-bit full scale (saturation)
DC_WINDOW = 100             # samples used for the DC level (about 1 s at 100 Hz)

LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
CSV_HEADER = ["pc_time", "count", "t_us", "ir", "red", "ax_mg", "ay_mg", "az_mg"]


class State:
    def __init__(self):
        self.connected = False
        self.buffer = b""
        self.last_rx_time = 0.0
        self.last_count = None
        self.samples_this_second = 0
        self.lost_total = 0
        self.lost_this_second = 0
        self.resets = 0
        self.bad_lines = 0
        self.total_samples = 0
        self.last_ir = None
        self.last_red = None
        self.ir_win = deque(maxlen=DC_WINDOW)
        self.red_win = deque(maxlen=DC_WINDOW)
        self.accel = None            # (ax, ay, az) latest
        self.log = None              # csv.writer
        self.log_file = None
        self.log_path = ""


state = State()
parser = LineParser()


def handle_ppg(count, t_us, ir, red, lost):
    state.lost_total += lost
    state.lost_this_second += lost
    state.last_count = count

    state.last_ir, state.last_red = ir, red
    state.ir_win.append(ir)
    state.red_win.append(red)
    state.samples_this_second += 1
    state.total_samples += 1
    state.last_rx_time = time.time()

    ax, ay, az = state.accel if state.accel is not None else ("", "", "")
    state.log.writerow([datetime.now().isoformat(timespec="milliseconds"),
                        count, t_us, ir, red, ax, ay, az])


def on_notify(_sender, data: bytearray):
    # BLE can split one line across several notifications; the shared parser buffers until '\n'
    # and validates every line strictly (see ppg_parse.py). Corrupted lines are counted, not used.
    for ev in parser.feed(bytes(data)):
        if ev[0] == "ppg":
            handle_ppg(*ev[1:])
        elif ev[0] == "acc":
            state.accel = (ev[1], ev[2], ev[3])
        elif ev[0] == "reset":
            state.resets += 1          # board restarted; not counted as loss
    state.bad_lines = parser.bad_lines


def on_disconnect(_client):
    state.connected = False
    print(f"[{datetime.now():%H:%M:%S}] DISCONNECTED")


def print_status():
    t = f"[{datetime.now():%H:%M:%S}]"
    rate = state.samples_this_second
    lost = state.lost_this_second
    state.samples_this_second = 0
    state.lost_this_second = 0

    if state.last_ir is None:
        print(f"{t} CONNECTED | waiting for data...")
        return

    ir_dc = sum(state.ir_win) / len(state.ir_win)
    red_dc = sum(state.red_win) / len(state.red_win)
    stale = time.time() - state.last_rx_time > NO_DATA_WARNING_S

    warnings = []
    if stale:
        warnings.append("NO DATA")
    if state.last_ir == 0 or state.last_red == 0:
        warnings.append("ir/red = 0 (sensor problem?)")
    if state.last_ir >= ADC_MAX or state.last_red >= ADC_MAX:
        warnings.append("SATURATED (lower LED current)")
    if ir_dc < NO_CONTACT_IR:
        warnings.append(f"IR DC < {NO_CONTACT_IR} (no contact?)")

    print(
        f"{t} CONNECTED | {rate} samples/s | lost {lost} (total {state.lost_total}) | "
        f"IR {state.last_ir} Red {state.last_red} | DC IR {ir_dc:.0f} Red {red_dc:.0f} | "
        f"bad lines {state.bad_lines}"
        + ("  <-- " + "; ".join(warnings) if warnings else "")
    )


def open_log():
    os.makedirs(LOG_DIR, exist_ok=True)
    state.log_path = os.path.join(LOG_DIR, f"ppg_log_{datetime.now():%Y%m%d_%H%M%S}.csv")
    state.log_file = open(state.log_path, "w", newline="")
    state.log = csv.writer(state.log_file)
    state.log.writerow(CSV_HEADER)


async def run():
    print(f"Logging to: {state.log_path}")
    while True:
        print(f"[{datetime.now():%H:%M:%S}] Scanning for '{DEVICE_NAME}'...")

        # Match by name OR by the Nordic UART service UUID (cached names can be stale).
        def match(d, adv):
            name = adv.local_name or d.name or ""
            return name == DEVICE_NAME or UART_SERVICE.lower() in [u.lower() for u in adv.service_uuids]

        device = await BleakScanner.find_device_by_filter(match, timeout=10.0)
        if device is None:
            print(f"[{datetime.now():%H:%M:%S}] Not found. Is the XIAO powered and advertising? Retrying...")
            continue

        print(f"[{datetime.now():%H:%M:%S}] Found {device.name} ({device.address}), connecting...")
        try:
            async with BleakClient(device, disconnected_callback=on_disconnect) as client:
                state.connected = True
                parser.new_connection()
                # last_count is deliberately kept so samples missed during a reconnect count as lost
                await client.start_notify(UART_TX_CHAR, on_notify)
                print(f"[{datetime.now():%H:%M:%S}] CONNECTED")
                while client.is_connected:
                    await asyncio.sleep(1.0)
                    if client.is_connected:
                        print_status()
                        state.log_file.flush()
        except Exception as e:  # connection failures, device vanished, etc.
            print(f"[{datetime.now():%H:%M:%S}] Connection error: {e}")
        state.connected = False
        await asyncio.sleep(1.0)


if __name__ == "__main__":
    open_log()
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        state.log_file.close()
        print(f"Samples saved: {state.total_samples} | lost: {state.lost_total} | "
              f"bad lines: {state.bad_lines} | board resets seen: {state.resets}")
        print(f"Data saved to {state.log_path}")

