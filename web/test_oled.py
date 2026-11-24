"""
Tests of the W5 OLED feed in server.py (no hardware needed):

    PPG\\.venv\\Scripts\\python.exe PPG\\web\\test_oled.py

Checks the text line "O,bpm,spo2,status,flags\\n" for every status word, the rate limiting of
OledFeeder (at most 2 lines/s on change, keep-alive 1/s), that the status codes match
OLED_ST_* in firmware\\ppg_logger\\oled_ui.h, that every line fits one BLE packet and is accepted by
the same rules as the C++ parser, and a replay through Hub/PpgProcessor.

W7 (SpO2 results status): the five tiers (98-100 NORMAL, 95-97 INSUFFICIENT, 92-94 DECREASED, 88-91 LOW,
< 88 CRITICAL) on the server, the same rule re-implemented from the constants of oled_ui.h (end-to-end over
every status and SpO2 value, so no false alert without a valid reading), the 1-bit bar patterns, the blink
timing (LOW about 1 Hz, CRITICAL inverted screen 2.5 Hz), that the text fits 128 px, that the bus load code
(one page per pass, bar-only redraw) and BLEUart bleuart(1024) are still there, and that nothing but the
screen is used (no buzzer / LED / motor).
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

# ---- 5. W7: SpO2 results status (tiers) on the server side ----
def stat_of(sp, status=dsp.STATUS_GOOD, grey=False):
    return {"status": status, "bpm": 72.0, "bpm_grey": False, "spo2": sp, "spo2_grey": grey}


TIER_EXPECT = [(100, "NORMAL"), (98, "NORMAL"), (97, "INSUFFICIENT"), (95, "INSUFFICIENT"), (94, "DECREASED"),
               (92, "DECREASED"), (91, "LOW"), (88, "LOW"), (87, "CRITICAL"), (50, "CRITICAL"), (0, "CRITICAL")]
bad_t = [(v, want, server.spo2_tier(stat_of(float(v)))) for v, want in TIER_EXPECT if server.spo2_tier(stat_of(float(v))) != want]
check("server tiers: 98-100 NORMAL, 95-97 INSUFFICIENT, 92-94 DECREASED, 88-91 LOW, <88 CRITICAL (all boundaries)", not bad_t, str(bad_t))
check("tier is decided on the WHOLE percent shown (97.5 -> 98 NORMAL, 97.49 -> INSUFFICIENT, 87.5 -> 88 LOW, 87.49 -> CRITICAL)",
      [server.spo2_tier(stat_of(x)) for x in (97.5, 97.49, 87.5, 87.49)] == ["NORMAL", "INSUFFICIENT", "LOW", "CRITICAL"])
no_read = [s for s in (dsp.STATUS_NO_CONTACT, dsp.STATUS_SETTLING, dsp.STATUS_MOTION, dsp.STATUS_POOR, dsp.STATUS_SATURATED,
                       "DISCONNECTED", "RECONNECTING") if server.spo2_tier(stat_of(85.0, s)) is not None]
check("no tier (no false alert) during NO CONTACT / ACQUIRING / MOTION / WEAK / SATURATED / DISCONNECTED / RECONNECTING, even with SpO2 85",
      not no_read, str(no_read))
check("no tier without a value, or while the value is on hold (greyed)",
      server.spo2_tier(stat_of(None)) is None and server.spo2_tier(stat_of(85.0, grey=True)) is None)

# ---- 6. W7: firmware (oled_ui.h) vs server: same tier rule, 1-bit patterns, blink timing, visual only ----
code = re.sub(r"//[^\n]*", "", re.sub(r"/\*.*?\*/", "", h, flags=re.S))        # header without comments
const = {m.group(1): int(m.group(2)) for m in re.finditer(r"const\s+(?:u?int\d+_t)\s+(OLED_[A-Z0-9_]+)\s*=\s*(\d+)\s*;", code)}
mins = [const.get(k) for k in ("OLED_SPO2_NORMAL_MIN", "OLED_SPO2_INSUFFICIENT_MIN", "OLED_SPO2_DECREASED_MIN", "OLED_SPO2_LOW_MIN")]
check("firmware tier limits == server SPO2_TIERS limits (98 / 95 / 92 / 88)",
      mins == [lo for _, lo in server.SPO2_TIERS if lo is not None] == [98, 95, 92, 88], str(mins))
TIER_NAMES = {m.group(1): int(m.group(2)) for m in re.finditer(r"OLED_TIER_([A-Z]+)\s*=\s*(\d+)", code)}
tier_texts = re.search(r"OLED_TIER_TEXT\[\d+\]\s*=\s*\{(.*?)\}", code, flags=re.S).group(1)
texts = re.findall(r'"([^"]*)"', tier_texts)
check("firmware tier texts: O2: NORMAL / O2: INSUFFICIENT / O2: DECREASED / HYPOXIA! LOW O2 / DANGER: CRITICAL",
      texts == ["", "O2: NORMAL", "O2: INSUFFICIENT", "O2: DECREASED", "HYPOXIA! LOW O2", "DANGER: CRITICAL"], str(texts))
# the longest text must fit 128 px: 9x15B (9 px per character) when it fits, else 7x13B (7 px per character)
# (character cells of these two fixed-width U8g2 fonts; the width is an assumption, the real screen is the final check)
fit = [(t, 9 * len(t) if 9 * len(t) <= 128 - 4 else 7 * len(t)) for t in texts[1:]]
check("every tier text fits the 128 px bar", all(w_ <= 128 for _, w_ in fit), str(fit))

def fw_tier(status_code, spo2, flags):
    """Python copy of oledTierOf() in oled_ui.h, built from the constants parsed out of the header."""
    if status_code != fw["STABLE"] or (flags & 2) or spo2 < 0:
        return 0
    for name, lim in (("NORMAL", mins[0]), ("INSUFFICIENT", mins[1]), ("DECREASED", mins[2]), ("LOW", mins[3])):
        if spo2 >= lim:
            return TIER_NAMES[name]
    return TIER_NAMES["CRITICAL"]


tier_by_num = {v: k for k, v in TIER_NAMES.items()}
bad_x = []
for word in words:
    for sp in [None] + [x / 2 for x in range(0, 201)]:
        for grey in (False, True):
            st_ = {"status": word, "bpm": 70.0, "bpm_grey": False, "spo2": sp, "spo2_grey": grey}
            ln = server.oled_line(st_).decode().strip().split(",")
            ft, want_t = fw_tier(int(ln[3]), int(ln[2]), int(ln[4])), server.spo2_tier(st_)
            if (tier_by_num[ft] if ft else None) != want_t:
                bad_x.append((word, sp, grey, ln, ft, want_t))
check("end to end: the tier the firmware derives from the 'O,...' line == the tier the page gets (every status, SpO2 0-100 in 0.5 steps, held or not)",
      not bad_x, str(bad_x[:3]))
check("firmware has no tier for a held (flags bit1) or missing value, or for any status except STABLE",
      fw_tier(fw["STABLE"], 85, 2) == 0 and fw_tier(fw["STABLE"], -1, 0) == 0
      and all(fw_tier(s_, 85, 0) == 0 for k_, s_ in fw.items() if k_ not in ("STABLE", "COUNT")))

# blink timing, as in oledBarPhase() / the inversion test in oledTick()
low_half, crit_half = const["OLED_BLINK_LOW_HALF_MS"], const["OLED_BLINK_CRIT_HALF_MS"]
ph = [(t_ // low_half) & 1 for t_ in range(0, 4000, 10)]
flips = sum(1 for a, b in zip(ph, ph[1:]) if a != b)
check("LOW (HYPOXIA): the bar alternates solid / outlined about once per second (full cycle 1.0 s)",
      low_half * 2 == 1000 and flips == 7, f"{flips} toggles in 4 s, half period {low_half} ms")
inv = [(t_ // crit_half) & 1 for t_ in range(0, 4000, 10)]
flips = sum(1 for a, b in zip(inv, inv[1:]) if a != b)
check("CRITICAL: the whole screen alternates normal / inverted fast (2.5 Hz), clearly faster than the LOW blink",
      crit_half < low_half and 2 <= 1000 / (2 * crit_half) <= 4 and flips >= 15, f"{flips} toggles in 4 s, half period {crit_half} ms")

# static checks of the drawing / bus code in oled_ui.h
check("NORMAL = thin outlined bar; INSUFFICIENT / DECREASED = solid bar with dark text; DECREASED has a dashed edge",
      "drawFrame(0, OLED_BAR_Y, OLED_W, OLED_BAR_H)" in code and "drawBox(0, OLED_BAR_Y, OLED_W, OLED_BAR_H)" in code
      and "setDrawColor(0)" in code and "tier == OLED_TIER_DECREASED" in code and "drawHLine" in code)
check("LOW blink = solid <-> thick (2 px) outline; CRITICAL = hardware inverse display (SSD1309 0xA7 / 0xA6)",
      "OLED_TIER_LOW && phase == 0" in code and "drawFrame(1, OLED_BAR_Y + 1" in code
      and "0xA7" in code and "0xA6" in code and "sendF" in code)
check("bus load kept small: still one 128-byte page per loop pass, blink redraws only the bar pages (y 48..63)",
      "updateDisplayArea(0, oledPage, 16, 1)" in code and "oledPage = OLED_BAR_Y / 8" in code)
ino = open(os.path.join(ROOT, "firmware", "ppg_logger", "ppg_logger.ino"), encoding="utf-8").read()
check("BLEUart bleuart(1024) kept; the loop still drains the sensor FIFO before oledPollRx / oledTick",
      re.search(r"BLEUart\s+bleuart\(\s*1024\s*\)", ino) is not None and "sensor.check();" in ino
      and ino.index("sensor.check();") < ino.index("oledTick(nowMs, sensorOK)"))
check("visual only: no buzzer / tone / extra pins / vibration motor in oled_ui.h",
      not re.search(r"\b(tone|noTone|analogWrite|digitalWrite|pinMode|buzzer|motor|vibrat)\w*", code, flags=re.I))

# the stat dict of the Hub carries the tier (what the page reads)
st_hub = hub.stat()
check("Hub.stat() has spo2_tier (None or one of the 5 names) and equals spo2_tier(stat)",
      "spo2_tier" in st_hub and st_hub["spo2_tier"] in (None, "NORMAL", "INSUFFICIENT", "DECREASED", "LOW", "CRITICAL")
      and st_hub["spo2_tier"] == server.spo2_tier(st_hub), str(st_hub["spo2_tier"]))

w = max(len(r[0]) for r in rows)
for name, ok, info in rows:
    print(f"{'PASS' if ok else 'FAIL'}  {name:<{w}}  {info}")
bad = sum(1 for r in rows if not r[1])
print(f"\n{len(rows) - bad}/{len(rows)} passed")
sys.exit(1 if bad else 0)
