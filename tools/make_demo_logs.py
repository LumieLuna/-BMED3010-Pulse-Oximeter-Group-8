"""
Generate SYNTHETIC PPG logs (no hardware needed) to test ppg_view.py.

    python PPG\\tools\\make_demo_logs.py            -> writes PPG\\logs\\demo_*.csv

These are fake signals made with numpy, in the same CSV format as ppg_capture.py:
    pc_time,count,t_us,ir,red,ax_mg,ay_mg,az_mg

  demo_contact_on.csv     pulse 72 BPM (textbook shape, raw value DROPS at systole),
                         DC about 100000, AC about 0.8 % peak-to-peak        -> expect PPG OK
  demo_contact_off.csv    no contact, tiny noisy values                         -> expect NO CONTACT
  demo_no_pulse.csv      high DC but only noise, no pulse                     -> expect NO PULSATILE COMPONENT
  demo_motion.csv        pulse + big accelerometer movement in the middle     -> PPG OK + motion shaded
  demo_with_loss.csv     pulse with 2 dropped chunks (count gaps)             -> reports lost samples
"""

import os
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

FS = 100
DURATION_S = 30
LOG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "logs")
HR_HZ = 1.2                                                           # 72 BPM


def _raw_shape(ph):
    """Un-normalised pulse over the beat phase 0..1 (see ppg_shape)."""
    sig = np.where(ph < 0.20, 0.05, 0.11)                             # fast rise, slower fall
    return np.exp(-0.5 * ((ph - 0.20) / sig) ** 2) + 0.30 * np.exp(-0.5 * ((ph - 0.52) / 0.06) ** 2)


def ppg_shape(t):
    """Textbook PPG pulse, zero mean and 1.0 peak-to-peak, LARGER = MORE BLOOD (systole up):
    steep systolic upstroke on the left, systolic peak, slower descent on the right, dicrotic
    notch (phase about 0.44), then the small dicrotic wave (about 0.52). An asymmetric Gaussian
    plus a small Gaussian. The widths are illustrative (chosen to resemble the measured real
    pulse: upstroke about 70 ms, descent about 3x slower), not fitted to data."""
    ref = _raw_shape(np.arange(0, 1, 0.001))                          # one cycle, to normalise
    return (_raw_shape((t * HR_HZ) % 1.0) - ref.mean()) / (ref.max() - ref.min())


def make(kind, rng):
    n = FS * DURATION_S
    t = np.arange(n) / FS
    count = np.arange(n)
    pulse = ppg_shape(t)                  # 72 BPM, larger = more blood

    if kind == "contact_off":
        ir = 2500 + rng.normal(0, 40, n)
        red = 2000 + rng.normal(0, 40, n)
    elif kind == "no_pulse":
        ir = 100000 + np.cumsum(rng.normal(0, 8, n)) * 0.1 + rng.normal(0, 30, n)
        red = 80000 + rng.normal(0, 30, n)
    else:
        drift = 1500 * np.sin(2 * np.pi * 0.05 * t)                  # slow baseline drift (breathing/pressure)
        # More blood absorbs more light, so the RAW ADC value goes DOWN at each systole (like the
        # real sensor); the viewer / website flip the sign so that the peak points up.
        ir = 100000 + drift - 800 * pulse + rng.normal(0, 40, n)
        red = 80000 + 0.8 * drift - 500 * pulse + rng.normal(0, 40, n)

    az = 1000 + rng.normal(0, 8, n)
    ax = rng.normal(0, 8, n)
    ay = rng.normal(0, 8, n)
    if kind == "motion":
        m = (t > 12) & (t < 18)
        ax = ax + m * 400 * np.sin(2 * np.pi * 2.0 * t)
        az = az + m * 300 * np.sin(2 * np.pi * 3.0 * t)
        ir = ir + m * 4000 * np.sin(2 * np.pi * 2.0 * t + 1.0)       # motion artifact on the PPG

    # t_us: bursty read-out (10 samples per burst), like the real firmware
    t_us = (np.floor(np.arange(n) / 10) * 10 / FS * 1e6).astype(np.int64) + 5_000_000

    df = pd.DataFrame({"count": count, "t_us": t_us, "ir": ir.round().astype(int), "red": red.round().astype(int),
                       "ax_mg": ax.round().astype(int), "ay_mg": ay.round().astype(int),
                       "az_mg": az.round().astype(int)})
    if kind == "with_loss":
        keep = np.ones(n, dtype=bool)
        keep[900:960] = False
        keep[2000:2030] = False
        df = df[keep]
    start = datetime(2026, 1, 1, 12, 0, 0)
    df.insert(0, "pc_time", [(start + timedelta(seconds=float(c) / FS)).isoformat(timespec="milliseconds")
                             for c in df["count"]])
    return df


def main():
    os.makedirs(LOG_DIR, exist_ok=True)
    rng = np.random.default_rng(1)
    for kind, name in [("contact_on", "demo_contact_on.csv"), ("contact_off", "demo_contact_off.csv"),
                       ("no_pulse", "demo_no_pulse.csv"), ("motion", "demo_motion.csv"),
                       ("with_loss", "demo_with_loss.csv")]:
        path = os.path.join(LOG_DIR, name)
        make(kind, rng).to_csv(path, index=False)
        print("wrote", path)


if __name__ == "__main__":
    main()
