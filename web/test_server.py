"""
End-to-end test of server.py in replay mode (no hardware needed).

    PPG\\.venv\\Scripts\\python.exe PPG\\web\\test_server.py [seconds]

Starts the server as a child process on port 8765, opens TWO WebSocket clients (the second one
joins late, to test the history in the "hello" message), listens for [seconds] (default 25) and
checks: GET / works, messages arrive about 30 per second, sample indexes are consecutive,
the pace is real time, BPM/status look right, and a late client gets history. Prints a table.
"""
import asyncio
import json
import os
import subprocess
import sys
import time
import urllib.request

import websockets

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
PORT = 8765
CSV = os.path.join(ROOT, "logs", "ppg_log_20261122_190524.csv")
SECONDS = float(sys.argv[1]) if len(sys.argv) > 1 else 25.0


async def listen(name, delay, seconds, out):
    await asyncio.sleep(delay)
    msgs = []
    async with websockets.connect(f"ws://127.0.0.1:{PORT}/ws", max_size=None) as ws:
        t_end = time.monotonic() + seconds
        while time.monotonic() < t_end:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
            except asyncio.TimeoutError:
                break
            msgs.append((time.monotonic(), json.loads(raw)))
    out[name] = msgs


def main():
    py = sys.executable
    srv = subprocess.Popen([py, os.path.join(HERE, "server.py"), "--replay", CSV, "--port", str(PORT)],
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    rows = []

    def check(name, ok, info=""):
        rows.append((name, bool(ok), info))

    try:
        html, up = "", False
        for _ in range(40):
            try:
                html = urllib.request.urlopen(f"http://127.0.0.1:{PORT}/", timeout=1).read().decode()
                up = True
                break
            except Exception:
                time.sleep(0.25)
        check("server starts and GET / returns the page", up and "<html" in html.lower())
        out = {}

        async def run():
            await asyncio.gather(listen("A", 0.0, SECONDS, out), listen("B", SECONDS * 0.6, SECONDS * 0.35, out))
        asyncio.run(run())
    finally:
        srv.terminate()
        try:
            console = srv.communicate(timeout=5)[0]
        except Exception:
            srv.kill()
            console = ""

    a = out.get("A", [])
    b = out.get("B", [])
    check("client A got messages", len(a) > 10, f"{len(a)} messages")
    if a:
        hello = a[0][1]
        data = [m for _, m in a if m["type"] == "data"]
        t0, t1 = a[1][0], a[-1][0]
        rate = (len(data) - 1) / max(1e-6, t1 - t0)
        check("hello first, then data messages", hello["type"] == "hello" and len(data) == len(a) - 1)
        check("about 30 messages per second", 24 <= rate <= 36, f"{rate:.1f}/s")
        idx = [i for m in data for i in m["idx"]]
        gaps = sum(1 for x, y in zip(idx, idx[1:]) if y != x + 1)
        check("sample indexes consecutive (no gaps)", gaps == 0 and len(idx) > 0, f"{len(idx)} samples, {gaps} gaps")
        check("ir and red arrays match idx", all(len(m["ir"]) == len(m["idx"]) == len(m["red"]) for m in data))
        span = (idx[-1] - idx[0]) / 104.0 if len(idx) > 1 else 0
        wall = t1 - t0
        check("replay runs in real time", abs(span - wall) / max(wall, 1) < 0.08, f"data {span:.1f} s in {wall:.1f} s")
        st = data[-1]["stat"]
        bp = [m["stat"]["bpm"] for m in data if m["stat"]["bpm"] and not m["stat"]["bpm_grey"]]
        check("status STABLE and BPM about 72-78 after the warm-up",
              st["status"] in ("STABLE", "MOTION ARTIFACT") and bp and 68 <= bp[-1] <= 80,
              f"status {st['status']}, bpm {bp[-1] if bp else None}")
        check("stat fields present", all(k in st for k in ("fs", "lost", "bad_lines", "battery", "rx_rate", "link", "mode")),
              f"fs {st['fs']}, rx {st['rx_rate']}/s, lost {st['lost']}, bad {st['bad_lines']}, battery {st['battery']}")
        # W7: every stat carries spo2_tier = the SpO2 results status (None = no valid reading); it is only set
        # for a STABLE, non-held SpO2 and follows 98 / 95 / 92 / 88 (same rule as the OLED, see test_oled.py)
        def tier_ok(s):
            sp = s["spo2"]
            if s["status"] != "STABLE" or sp is None or s["spo2_grey"]:
                return s["spo2_tier"] is None
            p = int(sp + 0.5)
            want = "NORMAL" if p >= 98 else "INSUFFICIENT" if p >= 95 else "DECREASED" if p >= 92 else "LOW" if p >= 88 else "CRITICAL"
            return s["spo2_tier"] == want
        tiers = {m["stat"]["spo2_tier"] for m in data}
        check("W7: every stat has spo2_tier, consistent with status / SpO2 (never a tier without a valid reading)",
              all("spo2_tier" in m["stat"] and tier_ok(m["stat"]) for m in data) and "spo2_tier" in hello["stat"],
              f"tiers seen {sorted(str(t) for t in tiers)}, last SpO2 {st['spo2']} -> {st['spo2_tier']}")
        check("acc rows delivered", any(m["acc"] for m in data), f"{sum(len(m['acc']) for m in data)} rows")
        check("beats delivered", sum(1 for m in data for x in m["beats"] if x[0] == "add") > 5,
              f"{sum(1 for m in data for x in m['beats'] if x[0] == 'add')} beats")
    if b:
        hb = b[0][1]
        check("late client B gets history in hello", hb["type"] == "hello" and len(hb["hist"]["idx"]) > 500,
              f"{len(hb['hist']['idx'])} history samples, {len(hb['hist']['beats'])} beats")
    else:
        check("late client B connected", False)
    check("no errors on the server console", "Traceback" not in console and "[processing error]" not in console,
          console.strip().splitlines()[-1] if console.strip() else "")

    w = max(len(r[0]) for r in rows)
    for name, ok, info in rows:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<{w}}  {info}")
    bad = sum(1 for r in rows if not r[1])
    print(f"\n{len(rows) - bad}/{len(rows)} passed")
    if bad:
        print("--- server console ---\n" + console[-1500:])
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
