"""
Tests for ppg_parse.LineParser (plain asserts, prints a pass/fail table).

    PPG\\.venv\\Scripts\\python.exe PPG\\tools\\test_ppg_parse.py

Also replays the real logs in PPG\\logs row by row through the parser and reports how many rows
were rejected (the two older logs contain corrupted lines).
"""
import csv
import os
import random
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ppg_parse import LineParser, battery_percent  # noqa: E402

LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
results = []


def check(name, cond, detail=""):
    results.append((name, bool(cond), detail))


def ppg_events(events):
    return [e for e in events if e[0] == "ppg"]


def t_basic():
    p = LineParser()
    ev = p.feed(b"0,1000,65000,55000\n1,11000,65010,55001\n")
    check("basic PPG lines", len(ppg_events(ev)) == 2 and p.bad_lines == 0)
    ev = p.feed(b"A,2,-143,810,-553\n")
    check("accel line", ev == [("acc", -143, 810, -553)])
    ev = p.feed(b"B,2,3770,0\n")
    check("battery line", ev == [("batt", 3770, 0)])


def t_split():
    p = LineParser()
    data = b"0,1000,65000,55000\n1,11000,65010,55001\n2,21000,65020,55002\n"
    n = 0
    for i in range(0, len(data), 7):          # arbitrary 7-byte BLE chunks
        n += len(ppg_events(p.feed(data[i:i + 7])))
    check("lines split across notifications", n == 3 and p.bad_lines == 0, f"{n} lines")


def t_validation():
    p = LineParser()
    p.feed(b"100,1000,65000,55000\n")
    p.feed(b"110000000,1000,65000,55000\n")      # count of 110 million
    check("count 110 million rejected", p.bad_lines == 1 and p.good_lines == 1)
    p.feed(b"101,2000,0,55000\n")                 # ir = 0
    p.feed(b"102,2000,65000,300000\n")            # red above 18 bit
    check("zero / over-range ir,red rejected", p.bad_lines == 3)
    p.feed(b"A,102,108000000,1,1\n")              # accel of 108 million
    p.feed(b"A,102,20000,1,1\n")                  # accel above 16000
    check("bad accel rejected", p.bad_lines == 5)
    p.feed(b"10x,1,2,3\nhello\n,,,\n1,2,3\n")
    check("garbage text rejected", p.bad_lines == 9)
    ev = p.feed(b"101,3000,65000,55000\n")
    check("good line after garbage still accepted", len(ppg_events(ev)) == 1 and ev[0][5] == 0)


def t_glued():
    p = LineParser()
    p.feed(b"500,1000,65000,55000\n")
    # half line lost and the next one glued on: "501,1100065010,55001"
    p.feed(b"501,11000,65010,55001\n502,2100065020,55002\n")
    ev = p.feed(b"503,31000,65030,55003\n")
    check("glued half line does not crash / is rejected or harmless",
          len(ppg_events(ev)) == 1 and p.last_count == 503)


def t_gap_and_reset():
    p = LineParser()
    p.feed(b"10,1,65000,55000\n")
    ev = p.feed(b"15,2,65000,55000\n")
    check("small gap counted as lost", ev[0][5] == 4 and p.lost_total == 4)
    # backwards step = board reset: needs two consecutive lines to be believed
    ev1 = p.feed(b"0,1,65000,55000\n")
    check("first line after a reset is held back", ev1 == [] and p.bad_lines == 1)
    ev2 = p.feed(b"1,2,65000,55000\n")
    check("reset confirmed by the next line", ev2[0] == ("reset",) and ev2[1][0] == "ppg"
          and p.resets == 1 and p.lost_total == 4)


def t_long_outage():
    p = LineParser()
    p.feed(b"10,1,65000,55000\n")
    ev = p.feed(b"5000,2,65000,55000\n")
    check("big forward jump held back", ev == [])
    ev = p.feed(b"5001,3,65000,55000\n")
    check("big forward jump confirmed (long outage)", len(ppg_events(ev)) == 1 and p.lost_total == 4990)


def t_garbage_buffer():
    p = LineParser()
    p.feed(b"x" * 5000)
    check("endless garbage without newline does not grow the buffer", len(p.buf) == 0 and p.bad_lines == 1)


def t_battery_pct():
    check("battery percent table", battery_percent(4.25) == 100 and battery_percent(3.0) == 0
          and 45 <= battery_percent(3.85) <= 50, f"3.85 V -> {battery_percent(3.85)}%")


def t_real_logs():
    """Replay every real log through the parser as text lines. Clean logs: nothing rejected."""
    for fn in sorted(os.listdir(LOG_DIR)):
        if not fn.startswith("ppg_log_"):
            continue
        p = LineParser()
        rows = 0
        last_acc = None
        with open(os.path.join(LOG_DIR, fn), newline="") as f:
            for r in csv.DictReader(f):
                rows += 1
                ax = r.get("ax_mg", "")
                acc = (ax, r.get("ay_mg", ""), r.get("az_mg", ""))
                if ax != "" and acc != last_acc:
                    p.feed(f"A,{r['count']},{acc[0]},{acc[1]},{acc[2]}\n".encode())
                    last_acc = acc
                p.feed(f"{r['count']},{r['t_us']},{r['ir']},{r['red']}\n".encode())
        clean = fn in ("ppg_log_20261122_185319.csv", "ppg_log_20261122_190524.csv")
        ok = (p.bad_lines == 0) if clean else True
        check(f"real log {fn}", ok,
              f"rows {rows}, good {p.good_lines}, rejected {p.bad_lines}, resets {p.resets}, lost {p.lost_total}")


if __name__ == "__main__":
    for fn in (t_basic, t_split, t_validation, t_glued, t_gap_and_reset, t_long_outage,
               t_garbage_buffer, t_battery_pct, t_real_logs):
        try:
            fn()
        except Exception as e:  # a crash is a failure, not a stop
            check(fn.__name__, False, f"EXCEPTION {e!r}")
    w = max(len(r[0]) for r in results)
    for name, ok, detail in results:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<{w}}  {detail}")
    bad = sum(1 for r in results if not r[1])
    print(f"\n{len(results) - bad}/{len(results)} passed")
    sys.exit(1 if bad else 0)
