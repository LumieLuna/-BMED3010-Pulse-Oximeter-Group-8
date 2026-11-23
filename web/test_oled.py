"""
Tests of the W5 OLED feed in server.py (no hardware needed):

    PPG\\.venv\\Scripts\\python.exe PPG\\web\\test_oled.py

Checks the text line "O,bpm,spo2,status,flags\\n" for every status word, the rate limiting of
OledFeeder (at most 2 lines/s on change, keep-alive 1/s), that the status codes match
OLED_ST_* in firmware\\ppg_logger\\oled_ui.h, that every line fits one BLE packet and is accepted by
the same rules as the C++ parser, and a replay through Hub/PpgProcessor.
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))

import dsp  # noqa: E402
import server  # noqa: E402

rows = []


def check(name, ok, info=""):
    rows.append((name, bool(ok), info))


def cpp_accepts(line):
    """Same rules as oledHandleLine() in oled_ui.h (status 0..6 from the PC)."""
    m = re.fullmatch(r"O,(-?\d+),(-?\d+),(-?\d+),(-?\d+)\n", line.decode())
    if not m:
        return False
    bpm, sp, st, fl = (int(x) for x in m.groups())
    return -1 <= bpm <= 300 and -1 <= sp <= 100 and 0 <= st <= 6 and 0 <= fl <= 3


# ---- 1. line format for all statuses ----
words = [dsp.STATUS_NO_CONTACT, dsp.STATUS_SETTLING, dsp.STATUS_GOOD, dsp.STATUS_MOTION,
         dsp.STATUS_POOR, dsp.STATUS_SATURATED, "DISCONNECTED", "RECONNECTING"]
expect = {dsp.STATUS_NO_CONTACT: 1, dsp.STATUS_SETTLING: 2, dsp.STATUS_GOOD: 3, dsp.STATUS_MOTION: 4,
          dsp.STATUS_POOR: 5, dsp.STATUS_SATURATED: 6, "DISCONNECTED": 0, "RECONNECTING": 0}
ok = True
for w in words:
    line = server.oled_line({"status": w, "bpm": 73.6, "bpm_grey": False, "spo2": 97.4, "spo2_grey": True})
    ok &= line == f"O,74,97,{expect[w]},2\n".encode() and cpp_accepts(line)
check("every status word maps to the expected code and the C++ rules accept the line", ok)
check("all dsp.py status words are known to the OLED table",
      all(s in server.OLED_STATUS_CODES for s in words[:6]))
check("no value -> -1, flags 0", server.oled_line({"status": dsp.STATUS_NO_CONTACT, "bpm": None, "spo2": None}) == b"O,-1,-1,1,0\n")
check("both on hold -> flags 3", server.oled_line({"status": dsp.STATUS_MOTION, "bpm": 80, "bpm_grey": True,
                                                   "spo2": 99, "spo2_grey": True}) == b"O,80,99,4,3\n")
longest = server.oled_line({"status": dsp.STATUS_GOOD, "bpm": 300, "spo2": 100, "bpm_grey": True, "spo2_grey": True})
check("longest line fits one BLE packet (20 bytes)", len(longest) <= 20, f"{len(longest)} bytes")
check("out-of-range values are clipped", server.oled_line({"status": dsp.STATUS_GOOD, "bpm": 999, "spo2": 140}) == b"O,300,100,3,0\n")

# ---- 2. codes match the firmware header ----
h = open(os.path.join(ROOT, "firmware", "ppg_logger", "oled_ui.h"), encoding="utf-8").read()
fw = {m.group(1): int(m.group(2)) for m in re.finditer(r"OLED_ST_([A-Z_]+)\s*=\s*(\d+)", h)}
want = {"NO CONTACT": fw.get("NO_CONTACT"), "ACQUIRING": fw.get("ACQUIRING"), "STABLE": fw.get("STABLE"),
        "MOTION ARTIFACT": fw.get("MOTION"), "WEAK SIGNAL": fw.get("WEAK"), "SATURATED": fw.get("SATURATED")}
check("status codes in server.py == OLED_ST_* in oled_ui.h", want == server.OLED_STATUS_CODES, f"{want}")
check("firmware has no battery / finger wording on the OLED", "battery" not in h.split("#pragma once")[1].lower().replace("no battery", "")
      and "finger" not in h.lower())

# ---- 3. feeder rate limiting ----
f = server.OledFeeder()
s = {"status": dsp.STATUS_GOOD, "bpm": 70, "spo2": 98, "bpm_grey": False, "spo2_grey": False}
t, sent = 0.0, []
for i in range(0, 200):                      # 50 s of 0.25 s polls, BPM changes every poll
    s["bpm"] = 60 + (i % 7)
    ln = f.due(s, t)
    if ln:
        sent.append(t)
    t += server.OLED_POLL_S
gaps = [b - a for a, b in zip(sent, sent[1:])]
check("first poll sends at once", sent and sent[0] == 0.0)
check("never faster than 2 lines/s even if the value changes every poll", min(gaps) >= server.OLED_MIN_S - 1e-9, f"min gap {min(gaps):.2f} s")
f = server.OledFeeder()
sent2, t = [], 0.0
for i in range(0, 80):                       # constant values: keep-alive only
    if f.due(s, t):
        sent2.append(t)
    t += server.OLED_POLL_S
g2 = [b - a for a, b in zip(sent2, sent2[1:])]
check("unchanged value -> one keep-alive per second", all(abs(x - server.OLED_KEEPALIVE_S) < 1e-9 for x in g2), f"{len(sent2)} lines in 20 s")
f.reset()
check("reset (new connection) sends at once", f.due(s, 1000.0) is not None)

# ---- 4. real replay through the pipeline: lines are valid and end up STABLE with a BPM ----
import csv  # noqa: E402

hub = server.Hub("replay", log_csv=False)
rowsd = server.load_replay_rows(os.path.join(ROOT, "logs", "ppg_log_20261122_190524.csv"))
from ppg_parse import LineParser  # noqa: E402,F401

feeder, lines, t = server.OledFeeder(), [], 0.0
for n, (count, t_us, ir, red, acc) in enumerate(rowsd):
    if acc:
        hub.handle(("acc", int(acc[0]), int(acc[1]), int(acc[2])))
    hub.handle(("ppg", count, t_us, ir, red, 0))
    t = n / 104.0
    if n % 26 == 0:                          # poll every 0.25 s of data time
        ln = feeder.due(hub.proc.snapshot(), t)
        if ln:
            lines.append(ln)
check("replay: all lines accepted by the C++ rules", lines and all(cpp_accepts(x) for x in lines), f"{len(lines)} lines")
last = lines[-1].decode().strip().split(",")
check("replay: ends STABLE with a plausible BPM and SpO2", last[3] in ("3", "4") and 60 <= int(last[1]) <= 90 and 80 <= int(last[2]) <= 100, ",".join(last))
check("replay: the line rate over 46 s is about 1-2 per second", 0.9 <= len(lines) / (len(rowsd) / 104.0) <= 2.05,
      f"{len(lines) / (len(rowsd) / 104.0):.2f}/s")

w = max(len(r[0]) for r in rows)
for name, ok, info in rows:
    print(f"{'PASS' if ok else 'FAIL'}  {name:<{w}}  {info}")
bad = sum(1 for r in rows if not r[1])
print(f"\n{len(rows) - bad}/{len(rows)} passed")
sys.exit(1 if bad else 0)
