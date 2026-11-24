"""
Live PPG website server (W2): FastAPI + WebSocket, one process owns the BLE link.

Run (from the Coding folder):
    PPG\\.venv\\Scripts\\python.exe PPG\\web\\server.py                       real board over BLE
    PPG\\.venv\\Scripts\\python.exe PPG\\web\\server.py --replay PPG\\logs\\ppg_log_20261122_190524.csv
    ... --replay <csv> --loop --speed 2        loop forever / 2x speed (replay only)
Open http://localhost:8000  (bound to 127.0.0.1 = this PC only, unless --host is given).

Do NOT run ppg_capture.py at the same time (a BLE peripheral accepts one connection).
In BLE mode this server also writes PPG\\logs\\ppg_log_*.csv in the ppg_capture.py format
(so ppg_view.py works on it). Replay mode writes nothing.

Data flow: source (BLE or replay) -> queue of raw bytes -> ppg_parse.LineParser (strict) ->
dsp.PpgProcessor (streaming) -> batches -> WebSocket /ws, about 30 messages per second.
The BLE callback only queues bytes; all processing happens in the asyncio loop.

WebSocket messages (JSON):
  {"type":"hello", "cfg":{...}, "hist":{"idx":[],"ir":[],"red":[],"beats":[],"acc":[]}, "stat":{...}}
  {"type":"data", "t":<server unix s>, "idx":[sample indexes], "ir":[...], "red":[...],
   "beats":[["add"|"del", idx], ...], "acc":[[idx,ax,ay,az,dyn_mg,motion], ...], "stat":{...}}
ir/red are band-passed and sign-flipped (peak = more blood). Sample index = firmware `count`.
stat = status, bpm, bpm_grey, spo2 (UNCALIBRATED), spo2_grey, spo2_tier (W7: NORMAL / INSUFFICIENT /
       DECREASED / LOW / CRITICAL, or null = no valid SpO2 reading), fs, rx_rate, lost, bad_lines,
       resets, link, link_text, mode, battery ({mv,pct,charging} or null), motion, dyn_mg, ...
All DSP thresholds live in dsp.py.
"""

import argparse
import asyncio
import csv
import json
import math
import os
import sys
import time
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import dsp  # noqa: E402
from ppg_parse import LineParser, battery_percent  # noqa: E402

DEVICE_NAME = "PPG-Logger"
UART_SERVICE = "6e400001-b5a3-f393-e0a9-e50e24dcca9e"   # Nordic UART service (copied from ppg_capture.py)
UART_TX_CHAR = "6e400003-b5a3-f393-e0a9-e50e24dcca9e"   # XIAO -> PC (notify)
UART_RX_CHAR = "6e400002-b5a3-f393-e0a9-e50e24dcca9e"   # PC -> XIAO (write); W5: OLED line, see oled_line()
LOG_DIR = os.path.join(ROOT, "logs")
STATIC_DIR = os.path.join(HERE, "static")
CSV_HEADER = ["pc_time", "count", "t_us", "ir", "red", "ax_mg", "ay_mg", "az_mg"]

SEND_HZ = 30.0
NO_DATA_S = 3.0                  # no data for this long -> DISCONNECTED
HISTORY_SAMPLES = 1200           # about 11 s, sent to a newly opened page
HISTORY_ACC = 150
BATT_STALE_S = 15.0              # battery value older than this is shown as n/a
CONSOLE_EVERY_S = 5.0
CLIENT_QUEUE = 120               # messages (4 s) a browser tab may lag behind before it is dropped

# ---- W5: values for the OLED on the board ----
# The board shows BPM / SpO2 / status; this PC computes them (dsp.py) and writes ONE short text line to the
# BLE UART RX characteristic:   O,<bpm>,<spo2>,<status code>,<flags>\n   (e.g. "O,74,98,3,0\n", 12 bytes)
#   bpm / spo2 : rounded integer, -1 = no value;  flags: bit0 = BPM on hold (grey), bit1 = SpO2 on hold.
# Rate: at most OLED_MIN_S between lines, and a keep-alive line every OLED_KEEPALIVE_S (the board shows
# "NO PC LINK" after 4 s of silence). The codes MUST match OLED_ST_* in firmware\ppg_logger\oled_ui.h.
OLED_STATUS_CODES = {"NO CONTACT": 1, "ACQUIRING": 2, "STABLE": 3, "MOTION ARTIFACT": 4,
                     "WEAK SIGNAL": 5, "SATURATED": 6}      # anything else (DISCONNECTED, ...) -> 0 = NO DATA
OLED_POLL_S = 0.25
OLED_MIN_S = 0.5                 # at most 2 lines per second when something changed
OLED_KEEPALIVE_S = 1.0           # otherwise one line per second


# ---- W7: SpO2 RESULTS STATUS (tiers by standard blood-oxygen levels) ----
# Visual only (page card 03 + OLED bottom bar), no buzzer / LED / motor. The tier is computed from the WHOLE
# percent (rounded half up, the number the page and the OLED show), highest tier first. SpO2 itself is the
# UNCALIBRATED placeholder 110 - 25R, so the tier is only as good as that number.
#   98-100 NORMAL | 95-97 INSUFFICIENT | 92-94 DECREASED | 88-91 LOW (HYPOXIA) | < 88 CRITICAL
# There is a tier ONLY for a valid reading: status STABLE, a value, and not "on hold" (greyed). During
# NO CONTACT / MOTION ARTIFACT / ACQUIRING / DISCONNECTED ... there is none (page: NO READING, OLED: status).
# The firmware (oled_ui.h) re-implements exactly this rule from the "O,..." line; test_oled.py cross-checks both.
SPO2_TIERS = (("NORMAL", 98), ("INSUFFICIENT", 95), ("DECREASED", 92), ("LOW", 88), ("CRITICAL", None))


def whole_percent(v):
    """Round half up (Python's round() is half-to-even, JavaScript's Math.round() is half-up)."""
    return int(math.floor(v + 0.5))


def spo2_tier(stat):
    """Tier name (see SPO2_TIERS) for a Hub.stat() dict, or None when there is no valid SpO2 reading."""
    sp = stat.get("spo2")
    if sp is None or stat.get("spo2_grey") or stat.get("status") != dsp.STATUS_GOOD:
        return None
    pct = whole_percent(sp)
    for name, lo in SPO2_TIERS:
        if lo is None or pct >= lo:
            return name
    return None


def oled_line(stat):
    """The text line for the board's OLED, from a Hub.stat() dict. Pure function (tested in test_oled.py)."""
    def num(v, hi):
        return -1 if v is None else max(0, min(hi, whole_percent(v)))
    flags = (1 if stat.get("bpm_grey") else 0) | (2 if stat.get("spo2_grey") else 0)
    code = OLED_STATUS_CODES.get(stat.get("status"), 0)
    return f"O,{num(stat.get('bpm'), 300)},{num(stat.get('spo2'), 100)},{code},{flags}\n".encode("ascii")


class OledFeeder:
    """Decides WHEN a line goes to the board: when the content changed (but not more often than
    OLED_MIN_S) or as a keep-alive every OLED_KEEPALIVE_S. Pure logic, no I/O (see test_oled.py)."""

    def __init__(self):
        self.last_line = None
        self.last_t = None

    def reset(self):                         # new BLE connection: send the current state at once
        self.last_line = self.last_t = None

    def due(self, stat, now):
        line = oled_line(stat)
        if self.last_t is None:
            send = True
        else:
            age = now - self.last_t
            send = (line != self.last_line and age >= OLED_MIN_S) or age >= OLED_KEEPALIVE_S
        if not send:
            return None
        self.last_line, self.last_t = line, now
        return line


class Hub:
    """Owns the parser, the DSP, the CSV log and the per-browser queues."""

    def __init__(self, mode, log_csv=True):
        self.mode = mode                         # "ble" or "replay"
        self.speed = 1.0                         # replay speed factor (the page needs it for its clock)
        self.queue = asyncio.Queue()
        self.parser = LineParser()
        self.proc = dsp.PpgProcessor()
        self.clients = set()                     # one asyncio.Queue per browser tab
        self.link = "scanning" if mode == "ble" else "replay"
        self.link_text = "starting"
        self.ever_connected = False
        self.last_rx = None                      # time.monotonic() of the last good PPG sample
        self.rx_n, self.rx_t0, self.rx_rate = 0, time.monotonic(), 0.0
        self.batt = None                         # (mV, charging, monotonic time)
        self.acc_last = None
        self.resets = 0
        self.b_idx, self.b_ir, self.b_red, self.b_beats, self.b_acc = [], [], [], [], []
        self.h_samples = deque(maxlen=HISTORY_SAMPLES)
        self.h_beats = deque(maxlen=64)
        self.h_acc = deque(maxlen=HISTORY_ACC)
        self.log_csv = log_csv and mode == "ble"
        self.log = self.log_file = None
        self.log_path = ""

    # ---------------- CSV log (BLE mode only) ----------------
    def open_log(self):
        if not self.log_csv:
            return
        os.makedirs(LOG_DIR, exist_ok=True)
        self.log_path = os.path.join(LOG_DIR, f"ppg_log_{datetime.now():%Y%m%d_%H%M%S}.csv")
        self.log_file = open(self.log_path, "w", newline="")
        self.log = csv.writer(self.log_file)
        self.log.writerow(CSV_HEADER)
        print(f"Logging to: {self.log_path}")

    def close_log(self):
        if self.log_file:
            self.log_file.close()
            self.log_file = None
            print(f"Data saved to {self.log_path}")

    def set_link(self, link, text=""):
        self.link, self.link_text = link, text
        if link == "connected":
            self.ever_connected = True

    # ---------------- consumer: bytes -> parser -> dsp ----------------
    async def consume(self):
        while True:
            item = await self.queue.get()
            try:
                if isinstance(item, bytes):
                    for ev in self.parser.feed(item):
                        self.handle(ev)
                elif item == "connected":
                    self.parser.new_connection()      # drop a half line; last_count kept (gap = lost)
                elif item == "restart":               # replay loop wrapped around
                    self.parser.last_count = None
                    self.parser.suspect = None
                    self.parser.new_connection()
                    self.proc.reset_all()
            except Exception as e:                    # one bad sample must not kill the server
                print(f"[processing error] {type(e).__name__}: {e}")

    def handle(self, ev):
        kind = ev[0]
        if kind == "ppg":
            _, count, t_us, ir, red, lost = ev
            out = self.proc.push_ppg(count, t_us, ir, red, lost)
            for idx, yi, yr in out["samples"]:
                self.b_idx.append(idx)
                self.b_ir.append(round(yi, 2))
                self.b_red.append(round(yr, 2))
                self.h_samples.append((idx, round(yi, 2), round(yr, 2)))
            for b in out["beats"]:
                self.b_beats.append(list(b))
                if b[0] == "add":
                    self.h_beats.append(b[1])
                elif b[1] in self.h_beats:
                    self.h_beats.remove(b[1])
            self.rx_n += 1
            self.last_rx = time.monotonic()
            if self.log:
                a = self.acc_last if self.acc_last else ("", "", "")
                self.log.writerow([datetime.now().isoformat(timespec="milliseconds"),
                                   count, t_us, ir, red, a[0], a[1], a[2]])
        elif kind == "acc":
            _, ax, ay, az = ev
            self.acc_last = (ax, ay, az)
            idx, dyn, motion = self.proc.push_acc(ax, ay, az)
            row = [idx, ax, ay, az, round(dyn, 1), bool(motion)]
            self.b_acc.append(row)
            self.h_acc.append(row)
        elif kind == "batt":
            self.batt = (ev[1], ev[2], time.monotonic())
        elif kind == "reset":
            self.resets += 1

    # ---------------- what the browser sees ----------------
    def battery_view(self):
        if not self.batt or time.monotonic() - self.batt[2] > BATT_STALE_S:
            return None
        mv, chg, _ = self.batt
        return {"mv": mv, "pct": battery_percent(mv / 1000.0), "charging": chg}

    def stat(self):
        now = time.monotonic()
        s = self.proc.snapshot()
        stale = self.last_rx is None or now - self.last_rx > NO_DATA_S
        if self.mode == "ble" and self.link != "connected":
            s["status"] = "RECONNECTING" if self.ever_connected else "DISCONNECTED"
        elif stale:
            s["status"] = "DISCONNECTED"
        if s["status"] in ("DISCONNECTED", "RECONNECTING"):
            s["bpm"] = s["spo2"] = None
            s["motion"] = False
        s.update(rx_rate=round(self.rx_rate, 1), lost=self.parser.lost_total,
                 bad_lines=self.parser.bad_lines, resets=self.resets,
                 link=self.link, link_text=self.link_text, mode=self.mode,
                 battery=self.battery_view())
        s["spo2_tier"] = spo2_tier(s)             # W7: results-status tier name or None (= NO READING)
        return s

    def hello(self):
        hs = list(self.h_samples)
        return json.dumps({
            "type": "hello",
            "cfg": {"window_s": 10.0, "fs": round(self.proc.fs, 2), "mode": self.mode, "speed": self.speed,
                    "motion_thresh_mg": dsp.MOTION_THRESH_MG},
            "hist": {"idx": [h[0] for h in hs], "ir": [h[1] for h in hs], "red": [h[2] for h in hs],
                     "beats": list(self.h_beats), "acc": list(self.h_acc)},
            "stat": self.stat(),
        }, separators=(",", ":"))

    async def broadcast_loop(self):
        last_print = time.monotonic()
        period = 1.0 / SEND_HZ
        next_tick = time.monotonic() + period
        while True:
            # Fixed schedule instead of sleep(period): on Windows the timer tick is about 15.6 ms,
            # so a plain sleep(33 ms) takes about 46 ms and the rate would drop to about 22/s.
            await asyncio.sleep(max(0.0, next_tick - time.monotonic()))
            now = time.monotonic()
            next_tick += period
            if next_tick < now:                       # fell far behind: do not burst to catch up
                next_tick = now + period
            if now - self.rx_t0 >= 3.0:               # 3 s window: a 1 s window jitters (timer granularity)
                self.rx_rate = self.rx_n / (now - self.rx_t0)
                self.rx_n, self.rx_t0 = 0, now
            msg = json.dumps({"type": "data", "t": round(time.time(), 3),
                              "idx": self.b_idx, "ir": self.b_ir, "red": self.b_red,
                              "beats": self.b_beats, "acc": self.b_acc, "stat": self.stat()},
                             separators=(",", ":"))
            self.b_idx, self.b_ir, self.b_red, self.b_beats, self.b_acc = [], [], [], [], []
            for q in list(self.clients):
                if q.full():                               # a stalled browser tab: cut it loose
                    self.clients.discard(q)
                    while not q.empty():
                        q.get_nowait()
                    q.put_nowait(None)                     # None = tell the websocket handler to close
                else:
                    q.put_nowait(msg)
            if self.log_file and int(now) % 2 == 0:
                self.log_file.flush()
            if now - last_print >= CONSOLE_EVERY_S:
                last_print = now
                s = self.stat()
                print(f"[{datetime.now():%H:%M:%S}] {s['link']:<10} {s['status']:<12} "
                      f"BPM {s['bpm']} SpO2(uncal.) {s['spo2']} | {s['rx_rate']} samples/s "
                      f"fs {s['fs']} | lost {s['lost']} bad {s['bad_lines']} | clients {len(self.clients)}")


# ============================== sources ==============================
async def ble_source(hub):
    """Scan, connect, notify; reconnect forever (copied from ppg_capture.py). The notify
    callback only queues bytes (fast); everything else happens in Hub.consume()."""
    from bleak import BleakClient, BleakScanner

    def stamp():
        return f"[{datetime.now():%H:%M:%S}]"

    def match(d, adv):
        name = adv.local_name or d.name or ""
        return name == DEVICE_NAME or UART_SERVICE.lower() in [u.lower() for u in adv.service_uuids]

    def on_notify(_sender, data):
        hub.queue.put_nowait(bytes(data))

    def on_disconnect(_client):
        hub.set_link("scanning", "disconnected")
        print(f"{stamp()} DISCONNECTED")

    while True:
        hub.set_link("scanning", f"scanning for '{DEVICE_NAME}'")
        print(f"{stamp()} Scanning for '{DEVICE_NAME}'...")
        try:
            device = await BleakScanner.find_device_by_filter(match, timeout=10.0)
        except Exception as e:
            print(f"{stamp()} Scan error: {e}")
            device = None
            await asyncio.sleep(2.0)
        if device is None:
            print(f"{stamp()} Not found. Is the XIAO powered and advertising? Retrying...")
            continue
        print(f"{stamp()} Found {device.name} ({device.address}), connecting...")
        hub.set_link("scanning", "connecting")
        try:
            async with BleakClient(device, disconnected_callback=on_disconnect) as client:
                hub.queue.put_nowait("connected")
                await client.start_notify(UART_TX_CHAR, on_notify)
                hub.set_link("connected", "connected")
                print(f"{stamp()} CONNECTED")
                feeder = OledFeeder()
                oled_errors = 0
                while client.is_connected:
                    await asyncio.sleep(OLED_POLL_S)
                    # W5: send the OLED line back to the board. A failed write only counts an error
                    # (it must never drop the PPG link); write-without-response = no extra round trip.
                    line = feeder.due(hub.stat(), time.monotonic())
                    if line is not None and client.is_connected:
                        try:
                            await client.write_gatt_char(UART_RX_CHAR, line, response=False)
                        except Exception as e:
                            oled_errors += 1
                            if oled_errors in (1, 10, 100):
                                print(f"{stamp()} OLED write failed ({oled_errors}x): {e}")
        except Exception as e:
            print(f"{stamp()} Connection error: {e}")
        hub.set_link("scanning", "reconnecting")
        await asyncio.sleep(1.0)


def load_replay_rows(path):
    """Rows of a ppg_capture CSV as (count, t_us, ir, red, acc_or_None); acc only when it changes."""
    rows, last = [], None
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            try:
                count, t_us, ir, red = int(r["count"]), int(r["t_us"]), int(r["ir"]), int(r["red"])
            except (KeyError, ValueError):
                continue
            acc = None
            if r.get("ax_mg", "") not in ("", None):
                cur = (r["ax_mg"], r["ay_mg"], r["az_mg"])
                if cur != last:
                    acc, last = cur, cur
            rows.append((count, t_us, ir, red, acc))
    return rows


async def replay_source(hub, path, loop=False, speed=1.0):
    """Plays a CSV back through the SAME queue -> parser -> dsp path as BLE. The pace follows
    `count` / fs (never t_us or wall-clock arrival time); data is sent in small bursts like BLE."""
    rows = load_replay_rows(path)
    if len(rows) < 10:
        raise SystemExit(f"Replay file has too few usable rows: {path}")
    first = rows[0][0]
    hub.speed = speed
    pace_fs = 104.0                                      # pacing rate (measured on our board)
    print(f"Replay: {len(rows)} samples from {path} at {speed:g}x" + (" (looping)" if loop else ""))
    hub.set_link("replay", "replay")
    while True:
        t0 = time.monotonic()
        batch = bytearray()
        for count, t_us, ir, red, acc in rows:
            due = t0 + (count - first) / pace_fs / speed
            if batch and (len(batch) > 300 or due - time.monotonic() > 0.02):
                hub.queue.put_nowait(bytes(batch))
                batch = bytearray()
            delay = due - time.monotonic()
            if delay > 0.0:
                await asyncio.sleep(delay)
            if acc:
                batch += f"A,{count},{acc[0]},{acc[1]},{acc[2]}\n".encode()
            batch += f"{count},{t_us},{ir},{red}\n".encode()
        if batch:
            hub.queue.put_nowait(bytes(batch))
        if not loop:
            break
        hub.queue.put_nowait("restart")
    print("Replay finished (the status will go to DISCONNECTED after 3 s).")
    while True:
        await asyncio.sleep(3600)



# ============================== FastAPI app ==============================
def build_app(hub, source_coro_factory):
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect
    from fastapi.responses import FileResponse
    from fastapi.staticfiles import StaticFiles

    def quiet_loop_errors(loop, context):
        """W4: on Windows, asyncio's Proactor loop prints a long traceback ("ConnectionResetError:
        [WinError 10054] ... forcibly closed by the remote host") every time a browser closes a
        connection abruptly (closing the Chrome tab or window). It is harmless, so it is hidden;
        every other asyncio error is still reported."""
        if isinstance(context.get("exception"), (ConnectionResetError, ConnectionAbortedError)):
            return
        loop.default_exception_handler(context)

    @asynccontextmanager
    async def lifespan(_app):
        asyncio.get_running_loop().set_exception_handler(quiet_loop_errors)
        hub.open_log()
        tasks = [asyncio.create_task(hub.consume()), asyncio.create_task(hub.broadcast_loop()),
                 asyncio.create_task(source_coro_factory(hub))]
        try:
            yield
        finally:
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            hub.close_log()

    app = FastAPI(lifespan=lifespan, title="PPG live")

    @app.get("/")
    async def index():
        return FileResponse(os.path.join(STATIC_DIR, "index.html"))

    @app.websocket("/ws")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        q = asyncio.Queue(maxsize=CLIENT_QUEUE)
        try:
            await websocket.send_text(hub.hello())
            hub.clients.add(q)
            while True:
                msg = await q.get()
                if msg is None:
                    break
                await websocket.send_text(msg)
        except (WebSocketDisconnect, RuntimeError):
            pass
        finally:
            hub.clients.discard(q)

    os.makedirs(STATIC_DIR, exist_ok=True)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    return app


def main():
    ap = argparse.ArgumentParser(description="Live PPG website (BLE or CSV replay).")
    ap.add_argument("--replay", metavar="CSV", help="play a ppg_capture CSV instead of using BLE")
    ap.add_argument("--loop", action="store_true", help="(replay) start again at the end")
    ap.add_argument("--speed", type=float, default=1.0, help="(replay) 1 = real time, 2 = twice as fast")
    ap.add_argument("--host", default="127.0.0.1", help="default 127.0.0.1 = this PC only")
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--no-log", action="store_true", help="(BLE) do not write a CSV")
    args = ap.parse_args()

    import uvicorn

    mode = "replay" if args.replay else "ble"
    if args.replay and not os.path.isfile(args.replay):
        print(f"Replay file not found: {args.replay}")
        return 1

    def source_coro_factory(hub):
        if mode == "replay":
            return replay_source(hub, args.replay, args.loop, max(0.1, args.speed))
        return ble_source(hub)

    # asyncio.Queue is created in Hub.__init__; on Python 3.10+ it binds to the loop on first use.
    hub = Hub(mode, log_csv=not args.no_log)
    app = build_app(hub, source_coro_factory)
    print(f"Open http://{'localhost' if args.host == '127.0.0.1' else args.host}:{args.port}   (Ctrl+C to stop)")
    uvicorn.run(app, host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())

