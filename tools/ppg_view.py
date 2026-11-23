"""
PPG Viewer - offline visualizer + diagnostics for CSV logs.

Usage (from the Coding folder, with the PPG virtual environment active):
    python PPG\\tools\\ppg_view.py PPG\\logs\\ppg_log_YYYYMMDD_HHMMSS.csv
    python PPG\\tools\\ppg_view.py <csv> --fs 100 --save out.png
    python PPG\\tools\\ppg_view.py <csv> --save out.png --no-show      (no window)
    python PPG\\tools\\ppg_view.py "Erica battery test\\battery_log_....csv"   (IMU/battery CSV)

Two kinds of CSV are understood:
  * PPG log from ppg_capture.py   (columns pc_time,count,t_us,ir,red,ax_mg,ay_mg,az_mg)
      -> full analysis: raw plot, band-pass filter, peaks, BPM, PSD, SpO2, motion, verdict.
  * Anything else (e.g. Erica's battery_log_*.csv)
      -> every numeric column is plotted against time, plus basic statistics. No PPG verdict.

Time base: by default "count" / fs (the sensor samples at a fixed rate, so the sample count
is the reliable clock). "t_us" is the time the firmware READ the sample out of the sensor
FIFO, which is bursty, so by default it is only used to report the measured rate and jitter.
Use --time t_us to use t_us as the clock instead.

ALL THRESHOLDS BELOW ARE HEURISTICS (UNVERIFIED on real data). SpO2 is UNCALIBRATED.
"""

import argparse
import sys

import numpy as np
import pandas as pd
from scipy import signal

# ----------------------------- Settings / heuristics -----------------------------
ADC_MAX = 262143              # 18-bit full scale
NO_CONTACT_IR_DC = 20000       # mean IR below this -> NO CONTACT (same heuristic as ppg_capture.py)
BAND_HZ = (0.5, 5.0)          # band-pass edges
FILTER_ORDER = 4
PULSE_BAND_HZ = (0.8, 2.5)    # a real resting pulse (48-150 BPM) should peak here
MIN_PERFUSION_PCT = 0.1       # AC/DC below this (%) -> very weak signal
MIN_BAND_SHARE = 0.30         # share of 0.5-5 Hz power near f0 and 2*f0 needed for "periodic"
SHARE_HALF_WIDTH_HZ = 0.2     # +/- window around f0 and 2*f0 for that share
PEAK_MIN_DIST_S = 0.4         # minimum distance between peaks
PEAK_PROM_STD = 0.5           # peak prominence = this * std(filtered)
BPM_RANGE = (30.0, 220.0)     # peak intervals outside this are ignored
SPO2_WINDOW_S = 5.0
SPO2_STEP_S = 1.0
MOTION_THRESH_MG = 100.0      # |accel magnitude - median| above this within a window -> motion
MOTION_WINDOW_S = 1.0
MIN_SAMPLES = 300             # need at least 3 s at 100 Hz for the PPG analysis


# ------------------------------------ Loading ------------------------------------
def load_csv(path):
    df = pd.read_csv(path)
    df.columns = [str(c).strip() for c in df.columns]
    return df


def is_ppg(df):
    return {"ir", "red"}.issubset(df.columns)


def trapezoid(y, x):
    """Own trapezoid integral (np.trapz was renamed/removed in newer numpy versions)."""
    y, x = np.asarray(y, dtype=float), np.asarray(x, dtype=float)
    if len(x) < 2:
        return 0.0
    return float(np.sum((y[1:] + y[:-1]) * np.diff(x)) / 2.0)


def unwrap_us(t_us):
    """micros() is uint32 and wraps every ~71.6 min: make it monotonic."""
    t = np.asarray(t_us, dtype=np.float64)
    wraps = np.cumsum(np.concatenate(([0], (np.diff(t) < -2**31).astype(int))))
    return t + wraps * 2.0**32


def longest_monotonic_segment(df):
    """Split on board resets (count going backwards) and keep the longest segment."""
    cnt = df["count"].to_numpy()
    breaks = np.where(np.diff(cnt) < 0)[0] + 1
    if len(breaks) == 0:
        return df, 0
    bounds = np.concatenate(([0], breaks, [len(df)]))
    k = int(np.argmax(np.diff(bounds)))
    return df.iloc[bounds[k]:bounds[k + 1]].reset_index(drop=True), len(breaks)


# --------------------------------- PPG analysis ---------------------------------
def prepare_ppg(df, time_base):
    """Clean the dataframe: numeric columns, drop bad rows, one continuous segment."""
    for c in df.columns:
        if c != "pc_time":
            df[c] = pd.to_numeric(df[c], errors="coerce")
    df = df.dropna(subset=["ir", "red"]).reset_index(drop=True)
    if "count" not in df.columns or df["count"].isna().any():
        df["count"] = np.arange(len(df))
    resets = 0
    if time_base != "t_us":
        df, resets = longest_monotonic_segment(df)
    df = df.drop_duplicates(subset="count").reset_index(drop=True)
    return df, resets


def band_psd_stats(ir_f, fs, hi):
    """Welch PSD, dominant frequency f0 in the band, and share of band power near f0/2*f0."""
    nper = int(min(len(ir_f), 10 * fs))
    f, pxx = signal.welch(ir_f, fs=fs, nperseg=nper, nfft=max(4096, nper))
    inb = (f >= BAND_HZ[0]) & (f <= hi)
    f0 = float(f[inb][np.argmax(pxx[inb])])
    near = np.zeros_like(f, dtype=bool)
    for h in (f0, 2 * f0):
        if h <= hi + SHARE_HALF_WIDTH_HZ:
            near |= np.abs(f - h) <= SHARE_HALF_WIDTH_HZ
    near &= inb
    total = trapezoid(pxx[inb], f[inb])
    share = trapezoid(pxx[near], f[near]) / total if total > 0 else 0.0
    return f, pxx, f0, share


def motion_flags(df, t_raw, fs):
    """Flag windows where the accelerometer magnitude deviates from its median."""
    cols = ["ax_mg", "ay_mg", "az_mg"]
    if not all(c in df.columns for c in cols):
        return None
    acc = df[cols]
    ok = acc.notna().all(axis=1).to_numpy()
    if ok.sum() < 10:
        return None
    mag = np.sqrt((acc.fillna(0.0) ** 2).sum(axis=1)).to_numpy()
    dev = np.abs(mag - np.median(mag[ok]))
    win = max(1, int(MOTION_WINDOW_S * fs))
    flag = np.zeros(len(mag), dtype=bool)
    for s in range(0, len(mag), win):
        seg = dev[s:s + win][ok[s:s + win]]
        if len(seg) and seg.max() > MOTION_THRESH_MG:
            flag[s:s + win] = True
    return dict(t=t_raw[ok], mag=mag[ok], flag=flag[ok], pct=100.0 * flag[ok].mean())


def spo2_windows(grid_t, ir_u, red_u, ir_f, red_f, fs):
    """UNCALIBRATED SpO2 = 110 - 25*R, R = (AC_red/DC_red)/(AC_ir/DC_ir), 5 s windows."""
    w, step = int(SPO2_WINDOW_S * fs), int(SPO2_STEP_S * fs)
    times, vals = [], []
    for s in range(0, len(grid_t) - w + 1, step):
        sl = slice(s, s + w)
        dc_i, dc_r = np.mean(ir_u[sl]), np.mean(red_u[sl])
        a_i, a_r = np.std(ir_f[sl]), np.std(red_f[sl])
        if dc_i > 0 and dc_r > 0 and a_i > 0:
            r = (a_r / dc_r) / (a_i / dc_i)
            times.append(grid_t[s + w // 2])
            vals.append(float(np.clip(110.0 - 25.0 * r, 0.0, 100.0)))
    return np.array(times), np.array(vals)



def estimate_fs(df, default=100.0):
    """Measured sample rate = (count span) / (t_us span). The MAX3010x on our board runs at
    about 104 Hz although 100 Hz is configured, so the nominal value must not be trusted."""
    try:
        if "t_us" in df.columns and df["t_us"].notna().all() and len(df) > 100:
            t = unwrap_us(df["t_us"].to_numpy())
            span = (t[-1] - t[0]) / 1e6
            cnt = df["count"].to_numpy(dtype=np.float64)
            if span > 1.0 and cnt[-1] > cnt[0]:
                return float((cnt[-1] - cnt[0]) / span)
    except Exception:
        pass
    return float(default)


def analyze_ppg(df, fs, time_base, invert=True):
    """Returns (result dict with everything the plots need, list of report lines).
    fs=None -> use the rate measured from the file (see estimate_fs)."""
    rep = []
    res = {"fs": fs}
    df, resets = prepare_ppg(df, time_base)
    n = len(df)
    res["n"] = n
    if fs is None:
        fs = estimate_fs(df)
        rep.append(f"Sample rate used          : {fs:.2f} Hz (measured from count / t_us; --fs overrides)")
    else:
        rep.append(f"Sample rate used          : {fs:g} Hz (from --fs)")
    res["fs"] = fs
    rep.append(f"Samples in file            : {n}")
    if resets:
        rep.append(f"WARNING: board reset {resets}x during the log; only the longest continuous segment is analysed")
    if n < MIN_SAMPLES:
        rep.append(f"Too few samples (< {MIN_SAMPLES}) for the PPG analysis.")
        res.update(verdict="TOO SHORT", notes=[], ok=False)
        return res, rep

    count = df["count"].to_numpy(dtype=np.int64)
    ir = df["ir"].to_numpy(dtype=np.float64)
    red = df["red"].to_numpy(dtype=np.float64)

    # ---- timing / gaps ----
    jumps = np.diff(count)
    lost = int(np.sum(jumps[jumps > 1] - 1))
    span_n = int(count[-1] - count[0] + 1)
    rep.append(f"Duration (count / fs)      : {span_n / fs:.1f} s")
    rep.append(f"Gaps in count              : {int(np.sum(jumps > 1))} events, {lost} samples lost "
               f"({100.0 * lost / span_n:.2f}%)")

    t_us = None
    if "t_us" in df.columns and df["t_us"].notna().all():
        t_us = unwrap_us(df["t_us"].to_numpy())
        dt_ok = (np.diff(t_us) / 1e6)[jumps == 1]     # consecutive samples only
        if len(dt_ok) > 10:
            rep.append(f"Sample interval (t_us)     : median {np.median(dt_ok) * 1e3:.2f} ms, "
                       f"std {np.std(dt_ok) * 1e3:.2f} ms  (bursty read-out is normal; "
                       f"nominal {1e3 / fs:.1f} ms)")
        span = (t_us[-1] - t_us[0]) / 1e6
        if span > 0:
            fs_meas = (count[-1] - count[0]) / span
            warn = "" if abs(fs_meas - fs) / fs < 0.05 else f"   <-- differs from --fs {fs:g}! try --fs {fs_meas:.0f}"
            rep.append(f"Effective rate (count/t_us): {fs_meas:.2f} Hz{warn}")

    # ---- validity ----
    zero = (ir <= 0) | (red <= 0)
    sat = (ir >= ADC_MAX) | (red >= ADC_MAX)
    ir_dc, red_dc = float(np.mean(ir)), float(np.mean(red))
    rep.append(f"Zero samples               : {100.0 * zero.mean():.2f}%")
    rep.append(f"Saturated samples (>= {ADC_MAX}): {100.0 * sat.mean():.2f}%")
    rep.append(f"Mean DC                    : IR {ir_dc:.0f}   Red {red_dc:.0f}")

    # ---- time axis + uniform grid ----
    if time_base == "t_us" and t_us is not None:
        t_raw = (t_us - t_us[0]) / 1e6
    else:
        t_raw = (count - count[0]) / fs
    grid_t = np.arange(0.0, t_raw[-1], 1.0 / fs)
    ir_u, red_u = np.interp(grid_t, t_raw, ir), np.interp(grid_t, t_raw, red)

    # ---- zero-phase band-pass ----
    hi = min(BAND_HZ[1], 0.9 * fs / 2.0)
    sos = signal.butter(FILTER_ORDER, [BAND_HZ[0], hi], btype="bandpass", fs=fs, output="sos")
    ir_f = signal.sosfiltfilt(sos, ir_u - np.mean(ir_u))
    red_f = signal.sosfiltfilt(sos, red_u - np.mean(red_u))
    if invert:
        # More blood = more light absorbed = LOWER raw ADC value. A conventional PPG display is
        # flipped so that the systolic peak points UP (fast upstroke, slower decay).
        ir_f, red_f = -ir_f, -red_f

    # ---- peaks + BPM ----
    peaks, _ = signal.find_peaks(ir_f, distance=max(1, int(PEAK_MIN_DIST_S * fs)),
                                 prominence=PEAK_PROM_STD * np.std(ir_f))
    bpm_t, bpm = np.array([]), np.array([])
    if len(peaks) >= 3:
        b = 60.0 / (np.diff(peaks) / fs)
        ok = (b >= BPM_RANGE[0]) & (b <= BPM_RANGE[1])
        bpm_t, bpm = grid_t[peaks[1:]][ok], b[ok]
    bpm_median = float(np.median(bpm)) if len(bpm) else float("nan")

    # ---- PSD ----
    psd_f, psd, f0, share = band_psd_stats(ir_f, fs, hi)

    # ---- perfusion index (AC/DC) ----
    ac_ir = float(np.percentile(ir_f, 95) - np.percentile(ir_f, 5))
    ac_red = float(np.percentile(red_f, 95) - np.percentile(red_f, 5))
    pi_ir = 100.0 * ac_ir / ir_dc if ir_dc > 0 else 0.0
    pi_red = 100.0 * ac_red / red_dc if red_dc > 0 else 0.0
    rep.append(f"AC/DC (perfusion index)    : IR {pi_ir:.3f}%   Red {pi_red:.3f}%   "
               f"(AC = 5-95 percentile spread of band-passed signal; < {MIN_PERFUSION_PCT}% = very weak)")
    rep.append(f"Dominant frequency (IR)    : {f0:.2f} Hz = {60 * f0:.0f} BPM; "
               f"{100 * share:.0f}% of 0.5-5 Hz band power near f0 and 2*f0")
    rep.append("Peak-based BPM (median)    : "
               + (f"{bpm_median:.0f} BPM from {len(bpm)} intervals" if len(bpm) else "n/a (too few peaks)"))

    # ---- SpO2 (UNCALIBRATED) ----
    sp_t, sp_v = spo2_windows(grid_t, ir_u, red_u, ir_f, red_f, fs)
    rep.append("SpO2 (UNCALIBRATED)       : "
               + (f"median {np.median(sp_v):.0f}% over {len(sp_v)} windows (placeholder 110-25R, NOT a medical value)"
                  if len(sp_v) else "n/a"))

    # ---- motion ----
    motion = motion_flags(df, t_raw, fs)
    rep.append(f"Motion (|accel| deviates > {MOTION_THRESH_MG:.0f} mg): {motion['pct']:.0f}% of the time"
               if motion else "Motion                     : no accelerometer data in this file")

    # ---- verdict ----
    notes = []
    weak = "NO PULSATILE COMPONENT (check hardware: LED current, contact, ambient light)"
    if zero.mean() > 0.5 or ir_dc < NO_CONTACT_IR_DC:
        verdict = "NO CONTACT"
    elif sat.mean() > 0.2:
        verdict = weak
        notes.append("signal is saturated: lower LED_CURRENT in the firmware")
    elif pi_ir < MIN_PERFUSION_PCT or not (PULSE_BAND_HZ[0] <= f0 <= PULSE_BAND_HZ[1]) or share < MIN_BAND_SHARE:
        verdict = weak
    else:
        verdict = "PPG OK"
    if motion and motion["pct"] > 30:
        notes.append("heavy motion in the recording; re-record while keeping still")

    res.update(ok=True, verdict=verdict, notes=notes, t_raw=t_raw, ir=ir, red=red, zero=zero, sat=sat,
               t=grid_t, ir_f=ir_f, red_f=red_f, peaks=peaks, bpm_t=bpm_t, bpm=bpm,
               bpm_median=bpm_median, psd_f=psd_f, psd=psd, f0=f0, share=share,
               spo2_t=sp_t, spo2=sp_v, motion=motion, hi=hi, inverted=invert)
    return res, rep



# ------------------------------------ Plotting ------------------------------------
def plot_ppg(res, title):
    import matplotlib.pyplot as plt
    from matplotlib.gridspec import GridSpec

    has_motion = res["motion"] is not None
    nrows = 5 if has_motion else 4
    fig = plt.figure(figsize=(14, 2.3 * nrows + 1))
    gs = GridSpec(nrows, 2, width_ratios=[3, 1], figure=fig)
    ax_raw = fig.add_subplot(gs[0, 0])
    ax_f = fig.add_subplot(gs[1, 0], sharex=ax_raw)
    ax_bpm = fig.add_subplot(gs[2, 0], sharex=ax_raw)
    ax_sp = fig.add_subplot(gs[3, 0], sharex=ax_raw)
    ax_acc = fig.add_subplot(gs[4, 0], sharex=ax_raw) if has_motion else None
    ax_psd = fig.add_subplot(gs[1:3, 1])
    ax_txt = fig.add_subplot(gs[0, 1])
    ax_txt.axis("off")

    t_raw, t = res["t_raw"], res["t"]

    # 1. raw IR / Red (separate y-axes), zero/saturated samples marked
    ax_raw.plot(t_raw, res["ir"], color="tab:red", lw=0.8, label="IR")
    ax_raw.set_ylabel("IR (ADC)", color="tab:red")
    ax_red = ax_raw.twinx()
    ax_red.plot(t_raw, res["red"], color="tab:blue", lw=0.8, label="Red")
    ax_red.set_ylabel("Red (ADC)", color="tab:blue")
    bad = res["zero"] | res["sat"]
    if bad.any():
        ax_raw.plot(t_raw[bad], res["ir"][bad], "kx", ms=5, label="zero/saturated")
        ax_raw.legend(loc="upper right", fontsize=8)
    ax_raw.set_title("Raw IR (left axis) and Red (right axis)", fontsize=10)

    # 2. filtered IR + peaks
    ax_f.plot(t, res["ir_f"], color="tab:red", lw=0.9)
    pk = res["peaks"]
    ax_f.plot(t[pk], res["ir_f"][pk], "kv", ms=5, label=f"{len(pk)} peaks")
    ax_f.set_ylabel("ADC counts")
    pol = "polarity flipped: peak = more blood" if res.get("inverted") else "raw polarity"
    ax_f.set_title(f"IR band-pass {BAND_HZ[0]}-{res['hi']:.1f} Hz (order {FILTER_ORDER}, zero-phase, {pol}) "
                   "+ detected peaks", fontsize=10)
    ax_f.legend(loc="upper right", fontsize=8)

    # 3. BPM
    if len(res["bpm"]):
        ax_bpm.plot(res["bpm_t"], res["bpm"], "o-", ms=3, lw=0.8, color="tab:green")
    else:
        ax_bpm.text(0.5, 0.5, "not enough peaks", transform=ax_bpm.transAxes, ha="center")
    ax_bpm.set_ylabel("BPM")
    ax_bpm.set_title("Instantaneous BPM from peak intervals", fontsize=10)

    # 4. SpO2 (uncalibrated)
    if len(res["spo2"]):
        ax_sp.plot(res["spo2_t"], res["spo2"], "s-", ms=3, lw=0.8, color="tab:purple")
    ax_sp.set_ylabel("SpO2 %")
    ax_sp.set_title("SpO2 estimate, 5 s windows - UNCALIBRATED placeholder (110 - 25R), not a medical value",
                    fontsize=10, color="darkred")

    # 5. accelerometer magnitude, motion windows shaded
    if has_motion:
        m = res["motion"]
        ax_acc.plot(m["t"], m["mag"], color="gray", lw=0.8)
        flag = m["flag"].astype(int)
        edges = np.flatnonzero(np.diff(np.concatenate(([0], flag, [0]))))
        for a, b in zip(edges[::2], edges[1::2]):
            ax_acc.axvspan(m["t"][a], m["t"][b - 1], color="orange", alpha=0.3)
        ax_acc.set_ylabel("|accel| mg")
        ax_acc.set_title(f"Accelerometer magnitude; orange = motion (deviation > {MOTION_THRESH_MG:.0f} mg)",
                         fontsize=10)
    (ax_acc if has_motion else ax_sp).set_xlabel("time (s)")

    # PSD with peak frequency marked
    mask = (res["psd_f"] >= 0) & (res["psd_f"] <= 8)
    ax_psd.semilogy(res["psd_f"][mask], res["psd"][mask] + 1e-12, color="tab:red")
    ax_psd.axvspan(*PULSE_BAND_HZ, color="green", alpha=0.15, label="expected pulse band")
    ax_psd.axvline(res["f0"], color="k", ls="--", label=f"peak {res['f0']:.2f} Hz ({60 * res['f0']:.0f}/min)")
    ax_psd.set_xlabel("frequency (Hz)")
    ax_psd.set_ylabel("PSD")
    ax_psd.set_title("Welch PSD of filtered IR", fontsize=10)
    ax_psd.legend(fontsize=8)

    ax_txt.text(0.0, 1.0, "VERDICT:\n" + res["verdict"], va="top", fontsize=11, fontweight="bold",
                color="green" if res["verdict"] == "PPG OK" else "darkred", wrap=True,
                transform=ax_txt.transAxes)
    fig.suptitle(title, fontsize=12)
    fig.tight_layout()
    return fig



def plot_generic(df, title):
    """Fallback for non-PPG CSVs (e.g. Erica's battery/IMU log): plot every numeric column."""
    import matplotlib.pyplot as plt

    x = np.arange(len(df), dtype=float)
    xlabel = "row"
    if "pc_time" in df.columns:
        tt = pd.to_datetime(df["pc_time"], errors="coerce")
        if tt.notna().all():
            x = (tt - tt.iloc[0]).dt.total_seconds().to_numpy()
            xlabel = "time (s)"
    cols = [c for c in df.columns if c not in ("pc_time", "count")
            and pd.to_numeric(df[c], errors="coerce").notna().any()]
    if not cols:
        return None
    fig, axes = plt.subplots(len(cols), 1, sharex=True, figsize=(12, 1.8 * len(cols) + 1), squeeze=False)
    for ax, c in zip(axes[:, 0], cols):
        ax.plot(x, pd.to_numeric(df[c], errors="coerce"), lw=0.9)
        ax.set_ylabel(c)
    axes[-1, 0].set_xlabel(xlabel)
    fig.suptitle(title + "  (not a PPG log: columns plotted as-is)", fontsize=11)
    fig.tight_layout()
    return fig


def report_generic(df):
    lines = [f"Rows                       : {len(df)}",
             "Columns                    : " + ", ".join(df.columns)]
    if "count" in df.columns:
        j = np.diff(pd.to_numeric(df["count"], errors="coerce").dropna().to_numpy())
        if len(j):
            lines.append(f"Gaps in count              : {int(np.sum(j > 1))} events, "
                         f"{int(np.sum(j[j > 1] - 1))} samples lost")
    if "pc_time" in df.columns:
        tt = pd.to_datetime(df["pc_time"], errors="coerce")
        if tt.notna().all() and len(tt) > 1:
            dur = (tt.iloc[-1] - tt.iloc[0]).total_seconds()
            if dur > 0:
                lines.append(f"Duration / mean rate       : {dur:.1f} s, {(len(df) - 1) / dur:.1f} rows/s")
    for c in df.columns:
        if c in ("pc_time", "count"):
            continue
        v = pd.to_numeric(df[c], errors="coerce").dropna()
        if len(v):
            lines.append(f"{c:<27}: min {v.min():g}  mean {v.mean():.1f}  max {v.max():g}  std {v.std():.1f}")
    return lines


# ------------------------------------- Main -------------------------------------
def main():
    ap = argparse.ArgumentParser(description="Visualize and diagnose a PPG capture CSV (or any CSV).")
    ap.add_argument("csv", help="path to the CSV file")
    ap.add_argument("--fs", type=float, default=None,
                    help="sample rate in Hz (default: measured from the file, about 104 Hz on our board)")
    ap.add_argument("--save", metavar="PNG", help="save the figure to this file")
    ap.add_argument("--no-show", action="store_true", help="do not open a window (use with --save)")
    ap.add_argument("--time", choices=["count", "t_us"], default="count",
                    help="time base: count/fs (default, reliable) or t_us (bursty)")
    ap.add_argument("--no-invert", action="store_true",
                    help="do not flip the polarity of the filtered signal (default: flipped so peaks point up)")
    args = ap.parse_args()

    import matplotlib
    if args.no_show:
        matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    try:
        df = load_csv(args.csv)
    except Exception as e:
        print(f"Cannot read '{args.csv}': {e}")
        return 1
    if df.empty:
        print("The CSV has no data rows.")
        return 1

    name = args.csv.replace("\\", "/").split("/")[-1]
    print("=" * 78)
    print(f"File: {args.csv}")
    print("=" * 78)

    if is_ppg(df):
        res, rep = analyze_ppg(df, args.fs, args.time, invert=not args.no_invert)
        print("\n".join(rep))
        print("-" * 78)
        print(f"VERDICT: {res['verdict']}")
        for note in res.get("notes", []):
            print(f"  note: {note}")
        print("(All thresholds are heuristics; SpO2 is UNCALIBRATED.)")
        fig = plot_ppg(res, name) if res["ok"] else None
    else:
        print("No 'ir'/'red' columns: not a PPG log. Plotting the available columns.")
        print("\n".join(report_generic(df)))
        fig = plot_generic(df, name)

    if fig is not None:
        if args.save:
            fig.savefig(args.save, dpi=130)
            print(f"Figure saved to {args.save}")
        if not args.no_show:
            plt.show()
    return 0


if __name__ == "__main__":
    sys.exit(main())

