"""
Offline tests for dsp.py: replay the real / demo CSV logs through the SAME parser + streaming
processor the website uses, then print a pass/fail table.

    PPG\\.venv\\Scripts\\python.exe PPG\\web\\test_dsp.py            (tests + table)
    PPG\\.venv\\Scripts\\python.exe PPG\\web\\test_dsp.py --detail   (also a per-5-second timeline)

Expectations come from AGENT_PLAN.md W1. All thresholds are heuristics.
"""
import csv
import os
import sys
from collections import Counter

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(ROOT, "tools"))
import dsp  # noqa: E402
from ppg_parse import LineParser  # noqa: E402

LOGS = os.path.join(ROOT, "logs")


def log_events(path):
    """CSV rows -> the same event tuples LineParser.feed() produces (accel only when it changes)."""
    p = LineParser()
    last_acc = None
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            if r.get("ax_mg", "") != "":
                acc = (r["ax_mg"], r["ay_mg"], r["az_mg"])
                if acc != last_acc:
                    last_acc = acc
                    for ev in p.feed(f"A,{r['count']},{acc[0]},{acc[1]},{acc[2]}\n".encode()):
                        yield ev
            for ev in p.feed(f"{r['count']},{r['t_us']},{r['ir']},{r['red']}\n".encode()):
                yield ev


def run_log(path, detail=False):
    proc = dsp.PpgProcessor()
    t_status, t_bpm, t_spo2, beats = [], [], [], {}
    n = 0
    for ev in log_events(path):
        if ev[0] == "acc":
            proc.push_acc(ev[1], ev[2], ev[3])
            continue
        if ev[0] != "ppg":
            continue
        out = proc.push_ppg(*ev[1:])
        for kind, c in out["beats"]:
            if kind == "add":
                beats[c] = True
            else:
                beats.pop(c, None)
        n += 1
        snap = proc.snapshot()
        t_status.append(snap["status"])
        t_bpm.append(snap["bpm"] if not snap["bpm_grey"] else None)
        t_spo2.append(snap["spo2"] if not snap["spo2_grey"] else None)
    fs = proc.fs
    res = dict(n=n, fs=fs, status=t_status, bpm=t_bpm, spo2=t_spo2, beats=sorted(beats), dur=n / fs)
    if detail:
        print(f"\n--- timeline {os.path.basename(path)} (every 5 s) ---")
        for s in range(0, n, int(5 * fs)):
            seg = slice(s, s + int(5 * fs))
            c = Counter(t_status[seg]).most_common(2)
            b = [x for x in t_bpm[seg] if x]
            sp = [x for x in t_spo2[seg] if x]
            print(f"{s / fs:6.1f}s  {c}  bpm={np.median(b) if b else None}  spo2={np.median(sp) if sp else None}")
    return res


def frac(res, status, t0=0.0, t1=1e9):
    fs = res["fs"]
    seg = res["status"][int(t0 * fs):int(min(t1, res["dur"]) * fs)]
    return seg.count(status) / max(1, len(seg))


def median_bpm(res, t0=0.0):
    v = [x for x in res["bpm"][int(t0 * res["fs"]):] if x]
    return float(np.median(v)) if v else None


def pulse_shape(path, displayed=False):
    """Beat-aligned median pulse of the filtered IR the website draws (W4 orientation check).
    Returns (max_up_slope, max_down_slope, n_beats), in peak-heights per second, measured within
    0.3 s before / after each systolic peak: a textbook systole-up PPG has a STEEP upstroke on
    the left and a SLOWER descent on the right (the old, wrongly oriented display had about
    1.1 : 1). Beats are located on the filtered signal itself (local maxima, >= 0.45 s apart),
    not with the beat detector under test."""
    from scipy import signal as sg
    proc = dsp.PpgProcessor()
    ys = []
    for ev in log_events(path):
        if ev[0] == "ppg":
            out = proc.push_ppg(*ev[1:])["samples"]
            if displayed:                                     # what the website draws (smoothed)
                ys.extend(s[1] for s in out)
            else:                                             # band-passed, unsmoothed (filter orientation)
                ys.append(proc.y_ir[proc.last_idx % proc.ring])
    y, fs = np.array(ys), proc.fs
    y = y[int(8 * fs):]                                   # skip the settling time
    pk, _ = sg.find_peaks(y, distance=int(0.45 * fs), prominence=0.5 * np.std(y))
    pre, post = int(0.45 * fs), int(0.75 * fs)
    segs = []
    for q in pk:
        if q - pre < 0 or q + post >= len(y):
            continue
        s = y[q - pre:q + post]
        lo = s[:pre].min()
        if y[q] - lo > 0:
            segs.append((s - lo) / (y[q] - lo))
    t = np.median(segs, axis=0)
    k = int(0.3 * fs)
    up = float(np.max(np.diff(t[pre - k:pre + 1]))) * fs
    dn = float(-np.min(np.diff(t[pre:pre + k + 1]))) * fs
    return up, dn, len(segs)


def display_vs_raw(path):
    """Run a log; return aligned arrays (settle skipped) of the DISPLAYED (smoothed) IR / Red and the
    UNsmoothed band-passed IR / Red of the same sample indexes, plus fs (W4c display smoothing)."""
    proc = dsp.PpgProcessor()
    raw, disp = {}, {}
    for ev in log_events(path):
        if ev[0] != "ppg":
            continue
        out = proc.push_ppg(*ev[1:])
        i = proc.last_idx
        raw[i] = (proc.y_ir[i % proc.ring], proc.y_red[i % proc.ring])
        for idx, yi, yr in out["samples"]:
            disp[idx] = (yi, yr)
    ks = [k for k in sorted(disp) if k in raw]
    ks = ks[int(8 * proc.fs):]                              # skip the settling time
    d = np.array([disp[k] for k in ks])
    r = np.array([raw[k] for k in ks])
    return d[:, 0], d[:, 1], r[:, 0], r[:, 1], proc.fs, ks


def rough(y):
    """Median over 5 s blocks of std(second difference) / std(signal): high = jagged."""
    w = int(5 * 104)
    v = [np.std(np.diff(y[a:a + w], 2)) / max(np.std(y[a:a + w]), 1e-9) for a in range(0, len(y) - w, w)]
    return float(np.median(v))


def beat_ensemble(y, peaks, pre=36, post=68):
    return np.mean([y[q - pre:q + post] for q in peaks if q - pre >= 0 and q + post < len(y)], axis=0)


def notch_depth(e, fs, start=20):
    """Depth of the dicrotic notch of an averaged beat (peak at index `start`), as a fraction of its
    peak-to-peak height: first local minimum after the peak and the next local maximum after it.
    Returns None if the beat has no notch."""
    from scipy import signal as sg
    d = e[start:]
    mins, _ = sg.find_peaks(-d[10:50])
    maxs, _ = sg.find_peaks(d[10:60])
    if not len(mins):
        return None
    m0 = mins[0] + 10
    after = [m for m in maxs + 10 if m > m0]
    return None if not after else float((d[after[0]] - d[m0]) / np.ptp(e))


def offline_bpm(path):
    """Median BPM and verdict of the offline viewer (ppg_view.py) on the same file."""
    import ppg_view
    df = ppg_view.load_csv(path)
    res, _ = ppg_view.analyze_ppg(df, None, "count")
    return res.get("bpm_median"), res.get("verdict")


def main():
    detail = "--detail" in sys.argv
    rows = []

    def check(name, ok, info):
        rows.append((name, bool(ok), info))

    def P(name):
        return os.path.join(LOGS, name)

    def fmt(x):
        return "n/a" if x is None else f"{x:.1f}"

    # ---- filter: no start-up spike, state kept ----
    bp = dsp.StreamingBandpass(104.0)
    ys = [bp.process(65000.0) for _ in range(300)]
    check("band-pass: constant input gives no start-up spike", max(abs(y) for y in ys) < 1e-6,
          f"max |y| = {max(abs(y) for y in ys):.2e}")
    t = np.arange(0, 20, 1 / 104.0)
    sig = 65000 + 150 * np.sin(2 * np.pi * 1.25 * t) + 3000 * (t / 20)
    bp = dsp.StreamingBandpass(104.0)
    chunked = np.array([bp.process(x) for x in sig])
    from scipy import signal as sg
    ref = sg.sosfilt(bp.sos, sig, zi=sg.sosfilt_zi(bp.sos) * sig[0])[0]
    check("band-pass: sample-by-sample equals one-shot causal filter", np.allclose(chunked, ref, atol=1e-6),
          f"max diff {np.max(np.abs(chunked - ref)):.2e}")

    # ---- synthetic logs ----
    r = run_log(P("demo_contact_on.csv"), detail)
    mb = median_bpm(r, 8)
    check("demo_contact_on: BPM about 72, STABLE", mb and abs(mb - 72) <= 3 and frac(r, "STABLE", 8) > 0.8,
          f"bpm {fmt(mb)}, STABLE {100 * frac(r, 'STABLE', 8):.0f}%")
    r = run_log(P("demo_contact_off.csv"), detail)
    check("demo_contact_off: NO CONTACT, no BPM", frac(r, "NO CONTACT") > 0.95 and median_bpm(r) is None,
          f"NO CONTACT {100 * frac(r, 'NO CONTACT'):.0f}%")
    r = run_log(P("demo_motion.csv"), detail)
    check("demo_motion: MOTION during 12-18 s", frac(r, "MOTION ARTIFACT", 12.5, 18.5) > 0.6,
          f"MOTION {100 * frac(r, 'MOTION ARTIFACT', 12.5, 18.5):.0f}% of 12.5-18.5 s, "
          f"{100 * frac(r, 'MOTION ARTIFACT', 0, 11):.0f}% before 11 s")
    fresh = [x for x in r["bpm"][int(13 * r["fs"]):int(18 * r["fs"])] if x]
    check("demo_motion: BPM greyed out during the motion", len(fresh) == 0,
          f"{len(fresh)} non-greyed BPM samples in 13-18 s")
    r = run_log(P("demo_no_pulse.csv"), detail)
    check("demo_no_pulse: not STABLE with a BPM", median_bpm(r) is None or frac(r, "STABLE") < 0.2,
          f"STABLE {100 * frac(r, 'STABLE'):.0f}%, WEAK {100 * frac(r, 'WEAK SIGNAL'):.0f}%, bpm {fmt(median_bpm(r))}")
    r = run_log(P("demo_with_loss.csv"), detail)
    mb = median_bpm(r, 8)
    check("demo_with_loss: BPM about 72 despite gaps", mb and abs(mb - 72) <= 4, f"bpm {fmt(mb)}")

    # ---- pulse orientation (W4): steep upstroke on the left, slower descent on the right ----
    for fn in ("demo_contact_on.csv", "ppg_log_20261122_190524.csv"):
        up, dn, nb = pulse_shape(P(fn))
        check(f"{fn[:-4]}: pulse is systole-up (upstroke steeper than descent)",
              nb >= 15 and up > 1.5 * dn,
              f"{nb} beats, max slope up {up:.1f}/s, down {dn:.1f}/s, ratio {up / max(dn, 1e-9):.1f}")

    for fn in ("demo_contact_on.csv", "ppg_log_20261122_190524.csv"):
        up, dn, nb = pulse_shape(P(fn), displayed=True)
        check(f"{fn[:-4]}: DISPLAYED (smoothed) pulse keeps the steep upstroke",
              nb >= 15 and up > 1.25 * dn,
              f"{nb} beats, max slope up {up:.1f}/s, down {dn:.1f}/s, ratio {up / max(dn, 1e-9):.1f}")

    # ---- display smoothing (W4c): smoother, same peak height, notch kept, no time shift ----
    from scipy import signal as sg
    for fn in ("ppg_log_20261123_062430.csv", "ppg_log_20261122_190524.csv"):
        di, dr, ri, rr, fs_, ks = display_vs_raw(P(fn))
        ref = sg.savgol_filter(ri, 31, 3)
        pk, _ = sg.find_peaks(ref, distance=int(0.45 * fs_), prominence=0.7 * np.std(ref))
        gi, gr = rough(ri) / rough(di), rough(rr) / rough(dr)
        pi_ = np.ptp(beat_ensemble(di, pk)) / np.ptp(beat_ensemble(ri, pk))
        pr_ = np.ptp(beat_ensemble(dr, pk)) / np.ptp(beat_ensemble(rr, pk))
        need = (1.3, 2.0) if fn == "ppg_log_20261123_062430.csv" else (1.05, 1.3)     # the 2026-11-22 finger log is already smooth
        check(f"{fn[8:23]}: IR / Red smoother (jaggedness down at least {need[0]}x / {need[1]}x)", gi >= need[0] and gr >= need[1],
              f"IR {gi:.2f}x, Red {gr:.2f}x ({len(pk)} beats)")
        check(f"{fn[8:23]}: systolic peak height kept (beat-averaged p2p within 4 %)",
              abs(pi_ - 1) <= 0.04 and abs(pr_ - 1) <= 0.04, f"IR {pi_:.3f}, Red {pr_:.3f}")
        lag = [int(np.argmax(sg.correlate(d - d.mean(), r - r.mean(), mode="full")) - (len(d) - 1))
               for d, r in ((di, ri), (dr, rr))]
        check(f"{fn[8:23]}: smoothed trace not shifted in time (cross-correlation lag 0)", lag == [0, 0], f"lags {lag}")
        check(f"{fn[8:23]}: sample indexes contiguous", all(b - a == 1 for a, b in zip(ks, ks[1:])), f"{len(ks)} samples")
    di, dr, ri, rr, fs_, ks = display_vs_raw(P("demo_contact_on.csv"))
    ref = sg.savgol_filter(ri, 31, 3)
    pk, _ = sg.find_peaks(ref, distance=int(0.45 * fs_), prominence=0.7 * np.std(ref))
    # align every beat on its own raw peak so that the averaged beat has its maximum at index 20
    pk = [q + int(np.argmax(ri[q - 4:q + 5])) - 4 for q in pk]
    e_raw, e_di, e_dr = (np.mean([y[q - 20:q + 80] for q in pk if q - 20 >= 0 and q + 80 < len(y)], axis=0) for y in (ri, di, dr))
    e_rr = np.mean([rr[q - 20:q + 80] for q in pk if q - 20 >= 0 and q + 80 < len(rr)], axis=0)
    n0, n1, n2, n0r = notch_depth(e_raw, fs_), notch_depth(e_di, fs_), notch_depth(e_dr, fs_), notch_depth(e_rr, fs_)
    check("demo_contact_on: dicrotic notch survives the smoothing (>= 75 % of the unsmoothed depth)",
          None not in (n0, n1, n2, n0r) and n1 >= 0.75 * n0 and n2 >= 0.75 * n0r,
          f"notch depth IR {n0} -> {n1}, Red {n0r} -> {n2}")
    # a data gap must not lose the last DISPLAY_DELAY samples of a trace nor repeat an index
    proc = dsp.PpgProcessor()
    seen, n = [], 0
    for ev in log_events(P("demo_contact_on.csv")):
        if ev[0] != "ppg":
            continue
        c = ev[1]
        if c > 1200 and c < 1300 + 400:                    # skip 400 counts: a long gap (restart)
            continue
        seen.extend(s[0] for s in proc.push_ppg(*ev[1:])["samples"])
        n += 1
        if n > 2600:
            break
    check("data gap: no repeated or backwards sample index in the display stream",
          all(b > a for a, b in zip(seen, seen[1:])) and len(seen) > 2000, f"{len(seen)} display samples")

    # ---- real logs ----
    f1 = "ppg_log_20261122_190524.csv"
    r = run_log(P(f1), detail)
    ob, ov = offline_bpm(P(f1))
    mb = median_bpm(r, 8)
    sp = [x for x in r["spo2"] if x]
    check("real clean log 190524: BPM 70-78 and STABLE", mb and 70 <= mb <= 78 and frac(r, "STABLE", 8) > 0.8,
          f"live {fmt(mb)}, offline viewer {fmt(ob)} ({ov}), STABLE {100 * frac(r, 'STABLE', 8):.0f}%, "
          f"fs {r['fs']:.2f}, SpO2(uncal.) {fmt(np.median(sp) if sp else None)}, beats {len(r['beats'])}")
    check("real clean log 190524: live BPM within 3 of the offline viewer", mb and ob and abs(mb - ob) <= 3,
          f"{fmt(mb)} vs {fmt(ob)}")
    f2 = "ppg_log_20261122_185319.csv"
    r = run_log(P(f2), detail)
    ob, ov = offline_bpm(P(f2))
    bpms = [x for x in r["bpm"] if x]
    wild = sum(1 for x in bpms if not (45 <= x <= 130))
    nongood = 1.0 - frac(r, "STABLE")
    check("real unstable log 185319: not-STABLE periods and no wild BPM",
          nongood > 0.05 and wild <= 0.05 * max(1, len(bpms)),
          f"offline viewer: {ov}; statuses {dict(Counter(r['status']))}; BPM range "
          f"{(min(bpms), max(bpms)) if bpms else None}, wild {wild}")
    for fn in ("ppg_log_20261122_175239.csv", "ppg_log_20261122_182952.csv"):
        r = run_log(P(fn), detail)
        bpms = [x for x in r["bpm"] if x]
        check(f"older corrupted log {fn[8:23]}: runs without error", r["n"] > 1000,
              f"{r['n']} samples, statuses {dict(Counter(r['status']))}, "
              f"BPM median {fmt(np.median(bpms) if bpms else None)}")

    w = max(len(x[0]) for x in rows)
    for name, ok, info in rows:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<{w}}  {info}")
    bad = sum(1 for x in rows if not x[1])
    print(f"\n{len(rows) - bad}/{len(rows)} passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

