"""
Streaming (causal, sample-by-sample) PPG signal processing for the live website.

Pure Python + numpy/scipy, no I/O, so it can be unit-tested (see test_dsp.py).

Pipeline per sample (the sample index n IS the firmware `count`, never the wall clock):
    raw IR/Red -> contact detection (hysteresis) -> causal 0.3-8 Hz Butterworth band-pass
    (filter state kept between samples) -> sign flip (peak = more blood) -> Elgendi
    two-moving-average beat detector -> beat tracker (refractory, competing candidates,
    two-cycle plausibility) -> BPM.  Filtered IR/Red + raw DC -> UNCALIBRATED SpO2.
    Accelerometer + amplitude gate -> motion artifact rejection.  Everything -> one status.
    DISPLAY PATH (W4c): the samples sent to the website are the band-passed signal smoothed by a
    centred Savitzky-Golay filter (IR 21/4, Red 25/4, see DISPLAY_SG_*), i.e. delayed by 12 samples
    (about 115 ms). Beat detection, quality and SpO2 use the UNsmoothed band-passed signal.

ALL THRESHOLDS ARE HEURISTICS (UNVERIFIED on many recordings). SpO2 IS UNCALIBRATED.
Elgendi W1 = 111 ms, W2 = 667 ms, beta = 0.02 (offset = beta * mean of the squared filtered
signal) are CONFIRMED by the user against Elgendi et al. 2013, PLoS ONE 8(10): e76585 (paper:
0.5-8 Hz 2nd-order Butterworth band-pass, centred moving averages). Here the band is
0.3-8 Hz, order 2 (W4, see BAND_HZ; 200 BPM = 3.3 Hz is well inside the band).
The moving averages are centred, so a beat is reported about 0.4-0.5 s after it happened
(the plan guessed 0.25 s; the 667 ms window needs 0.33 s of look-ahead).
The refractory / "lagged beat" / "two completed cycles" logic is the interpretation of a
teammate's note; the user confirmed that this reading is correct.
"""

from collections import deque

import numpy as np
from scipy import signal

# ------------------------------- tunable constants -------------------------------
ADC_MAX = 262143
DEFAULT_FS = 104.0               # measured on our board (about 103.97 Hz); re-estimated online
# W4: was 0.5-5 Hz, order 4. A CAUSAL 4th-order filter with a 5 Hz corner has so much phase
# distortion that a real pulse is drawn "backwards" (slow rise of about 210 ms, then a fast drop of
# about 60 ms). 0.3-8 Hz, order 2 (= 4 poles) keeps the textbook shape (upstroke about 70 ms, slow
# descent with the dicrotic shoulder) and still gives the same BPM (tests: 13/13). Measured on
# ppg_log_20261122_190524.csv against a zero-phase 0.5-10 Hz reference; 0.5-8 Hz order 2 is the
# Elgendi paper's band and also works, but its descent is faster than the reference.
BAND_HZ = (0.3, 8.0)
FILTER_ORDER = 2
FS_REDESIGN_FRAC = 0.02          # recompute the filter if the measured fs moves by more than 2 %

CONTACT_OFF_IR = 20000            # contact off when the 0.5 s mean IR is below this
CONTACT_ON_IR = 30000             # contact on when it is above this (hysteresis)
CONTACT_AVG_S = 0.5
SETTLE_S = 3.0                   # SETTLING after contact-on (filter warm-up)

ELG_W1_S = 0.111                 # peak window (Elgendi 2013)
ELG_W2_S = 0.667                 # beat window
ELG_BETA = 0.02                  # offset = beta * mean(z)
ELG_MEAN_S = 3.0                 # window for mean(z) (paper: whole record; trailing here)
ELG_MAX_BLOCK_S = 2.0

REFRACTORY_S = 0.3               # user decision: miners under exertion -> up to 200 BPM (was 0.4 s = 150 BPM)
INTERVAL_RATIO = (0.6, 1.6)      # accepted interval vs. median of the last two intervals
SUSPECT_STREAK_RESET = 3         # this many suspect candidates in a row = the rhythm really changed
COMPETE_MARGIN = 0.10            # score difference needed to prefer the later of two close candidates
STALE_RHYTHM_S = 8.0             # no accepted beat for this long: forget the old intervals
BPM_RANGE = (30.0, 220.0)
BPM_MEDIAN_N = 8
BPM_MIN_INTERVALS = 2            # 2 intervals = 3 good beats (the plan: "fewer than 3 good beats -> --")
BPM_SMOOTH = 0.4                 # weight of the newest median in the smoothed BPM
BPM_JUMP_FRAC = 0.15             # a change larger than this skips the smoothing
HOLD_LAST_GOOD_S = 5.0           # greyed-out hold of the last good BPM / SpO2

SPO2_WINDOW_S = 5.0
SPO2_MIN_S = 3.0
SPO2_STEP_S = 1.0
SPO2_MEDIAN_N = 5

MOTION_THRESH_MG = 100.0         # | |a| - median(|a|, 5 s) | above this = motion
MOTION_WINDOW_S = 1.0
MOTION_HOLDOFF_S = 1.0
ACC_BASE_N = 50                  # about 5 s of accelerometer samples (10 per second)
ACC_MIN_N = 10
AMP_GATE = 6.0                   # |filtered| above this x recent median |filtered| = artifact
AMP_MEDIAN_S = 10.0
AMP_MIN_S = 3.0
ARTIFACT_HOLD_S = 1.0

QUALITY_WINDOW_S = 5.0
QUALITY_MIN_S = 3.0
QUALITY_STEP_S = 1.0
AC_LAG_S = (0.3, 1.5)            # autocorrelation lags searched (40-200 BPM)
AC_MIN_SCORE = 0.30              # normalised autocorrelation peak needed for "periodic"
PERFUSION_MIN_PCT = 0.05         # (p95 - p5 of filtered IR) / mean IR, in percent
POOR_AFTER_FAILS = 2             # consecutive failed checks before POOR SIGNAL is shown

MAX_INTERP_SAMPLES = 52          # lost samples up to ~0.5 s are filled by linear interpolation
FS_PLAUSIBLE = (50.0, 200.0)
RING_SIZE = 4096                 # samples kept per ring (about 39 s)

# Display-path smoothing (W4c). The website plots a smoothed copy of the band-passed signal; the beat
# detector, quality check and SpO2 keep using the UNSMOOTHED band-passed signal (y_ir / y_red), so BPM
# and SpO2 are not affected. A Savitzky-Golay filter is a linear-phase FIR (a local polynomial fit): it
# is delayed by (window-1)/2 samples (output for sample n is emitted when sample n + 12 has arrived,
# i.e. a CAUSAL, fixed-latency display filter) and it keeps the systolic peak and the dicrotic notch
# far better than a low-pass of 4-5 Hz. Measured on the real forehead logs (ensemble-averaged beat):
# IR SG 21/4 keeps 99-101 % of the peak-to-peak height, Red SG 25/4 about 98-102 %, while the
# second-difference roughness drops by 1.5x (IR) and 2.5-3x (Red); synthetic notch depth 0.107 -> 0.101
# (IR) / 0.093 (Red). The Red channel is about 5x noisier on the forehead, hence the longer window.
DISPLAY_SG_IR = (21, 4)          # (window in samples, polynomial order)
DISPLAY_SG_RED = (25, 4)
DISPLAY_N = max(DISPLAY_SG_IR[0], DISPLAY_SG_RED[0])     # ring of band-passed samples (odd)
DISPLAY_DELAY = (DISPLAY_N - 1) // 2                     # samples between "now" and the smoothed sample


def _sg_kernel(window, order):
    """Centred Savitzky-Golay smoothing weights, zero-padded to DISPLAY_N taps (both channels are
    emitted for the same sample index)."""
    k = np.zeros(DISPLAY_N)
    pad = (DISPLAY_N - window) // 2
    k[pad:pad + window] = signal.savgol_coeffs(window, order)
    return k


SG_KERNEL_IR = _sg_kernel(*DISPLAY_SG_IR)
SG_KERNEL_RED = _sg_kernel(*DISPLAY_SG_RED)

# Formal telemetry wording (W4c). The Python names are kept; only the text changed:
#   GOOD -> STABLE, SETTLING -> ACQUIRING, MOTION -> MOTION ARTIFACT, POOR SIGNAL -> WEAK SIGNAL.
STATUS_NO_CONTACT = "NO CONTACT"
STATUS_SETTLING = "ACQUIRING"
STATUS_GOOD = "STABLE"
STATUS_MOTION = "MOTION ARTIFACT"
STATUS_POOR = "WEAK SIGNAL"
STATUS_SATURATED = "SATURATED"



# ------------------------------- sample-rate estimate -------------------------------
class FsEstimator:
    """Sample rate from `count` versus `t_us` (a slowly updating median, starts at DEFAULT_FS).
    t_us is bursty (samples are read out of the sensor FIFO in groups), so only long spans
    (>= 5 s, one checkpoint per second, up to 12 s) are used."""

    def __init__(self, default=DEFAULT_FS):
        self.default = default
        self.reset()

    def reset(self):
        self.fs = getattr(self, "fs", self.default)      # same board: keep the measured rate
        self.cps = deque(maxlen=12)
        self.estimates = deque(maxlen=5)
        self.wrap = 0.0
        self.last_t = None

    def update(self, count, t_us):
        if self.last_t is not None:
            if t_us < self.last_t - 2 ** 31:
                self.wrap += 2.0 ** 32               # micros() wrapped (every ~71.6 min)
            elif t_us < self.last_t:
                self.reset()                         # went backwards without a wrap: restart
        self.last_t = t_us
        tt = (t_us + self.wrap) / 1e6
        if not self.cps or tt - self.cps[-1][1] >= 1.0:
            self.cps.append((count, tt))
            if len(self.cps) >= 6:
                c0, t0 = self.cps[0]
                c1, t1 = self.cps[-1]
                if t1 - t0 >= 5.0 and c1 > c0:
                    est = (c1 - c0) / (t1 - t0)
                    if FS_PLAUSIBLE[0] <= est <= FS_PLAUSIBLE[1]:
                        self.estimates.append(est)
                        self.fs = float(np.median(self.estimates))
        return self.fs


# ------------------------------- causal band-pass -------------------------------
class StreamingBandpass:
    """Butterworth band-pass (BAND_HZ, FILTER_ORDER; second-order sections) applied causally with
    scipy.signal.sosfilt; the state `zi` is carried from sample to sample and initialised from
    the FIRST sample (sosfilt_zi), so there is no start-up spike. Never re-filter a window
    from zero state (that was the old bug)."""

    def __init__(self, fs):
        self.design(fs)
        self.zi = None

    def design(self, fs):
        hi = min(BAND_HZ[1], 0.9 * fs / 2.0)
        self.sos = signal.butter(FILTER_ORDER, [BAND_HZ[0], hi], btype="bandpass", fs=fs, output="sos")
        self.zi_unit = signal.sosfilt_zi(self.sos)
        self.fs = fs

    def set_fs(self, fs):
        """New coefficients, state kept (a change of a few percent gives a tiny glitch)."""
        self.design(fs)

    def reset(self):
        self.zi = None

    def process(self, x):
        if self.zi is None:
            self.zi = self.zi_unit * float(x)
        y, self.zi = signal.sosfilt(self.sos, np.array([float(x)]), zi=self.zi)
        return float(y[0])



# ------------------------------- beat tracker -------------------------------
class BeatTracker:
    """Decides which Elgendi candidates become beats, and turns beats into a BPM.

    Rules (interpretation of the teammate's notes, confirmed by the user):
      * refractory: a candidate closer than REFRACTORY_S to the last accepted beat is not a new
        beat. It COMPETES with the last beat ("lagged beat"): the one with the better score
        (height + how well its interval fits the rhythm) is kept, the other is cancelled.
      * two completed cycles: a new interval must be within INTERVAL_RATIO x the median of the
        last two accepted intervals, otherwise it is suspect and kept out of the BPM.
        A suspect interval that is too long (a beat was missed) moves the reference beat without
        adding an interval; one that is too short is dropped.
        SUSPECT_STREAK_RESET suspects in a row = the rhythm really changed, start over.
    A beat entry is [sample_index, height, interval_in_seconds_or_None].
    """

    def __init__(self):
        self.beats = deque(maxlen=BPM_MEDIAN_N + 2)
        self.streak = 0
        self.bpm_s = None

    def reset(self):
        self.beats.clear()
        self.streak = 0
        self.bpm_s = None

    @staticmethod
    def _intervals(beats):
        return [b[2] for b in beats if b[2] is not None]

    def _expected(self, beats):
        iv = self._intervals(beats)
        if len(iv) < 2:
            return None
        return float(np.median(iv[-2:]))

    def n_intervals(self):
        return len(self._intervals(self.beats))

    def raw_bpm(self):
        iv = self._intervals(self.beats)[-BPM_MEDIAN_N:]
        if len(iv) < BPM_MIN_INTERVALS:
            return None
        return 60.0 / float(np.median(iv))

    def _update_bpm(self):
        raw = self.raw_bpm()
        if raw is None:
            self.bpm_s = None
        elif self.bpm_s is None or abs(raw - self.bpm_s) / self.bpm_s > BPM_JUMP_FRAC:
            self.bpm_s = raw
        else:
            self.bpm_s += BPM_SMOOTH * (raw - self.bpm_s)

    @staticmethod
    def _score(height, interval, hmed, expected):
        err = 0.0
        if interval is not None and expected is not None:
            err = abs(interval - expected) / expected
        return (height / hmed if hmed > 0 else 1.0) - err

    def _restart(self, idx, height):
        self.beats.clear()
        self.beats.append([idx, height, None])
        self.streak = 0
        self.bpm_s = None
        return [("add", idx)]

    def add(self, idx, height, fs):
        """Offer a candidate. Returns a list of events ("add", idx) / ("del", idx)."""
        if not self.beats or (idx - self.beats[-1][0]) > STALE_RHYTHM_S * fs:
            return self._restart(idx, height)
        last = self.beats[-1]
        dt = (idx - last[0]) / fs
        if dt <= 0:
            return []
        lo_s, hi_s = 60.0 / BPM_RANGE[1], 60.0 / BPM_RANGE[0]

        if dt < REFRACTORY_S:                                   # competing candidates
            before = list(self.beats)[:-1]
            prev = before[-1] if before else None
            expected = self._expected(before)
            hs = [b[1] for b in before]
            hmed = float(np.median(hs)) if hs else max(last[1], height)
            cand_int = (idx - prev[0]) / fs if prev is not None else None
            if cand_int is not None and not (lo_s <= cand_int <= hi_s):
                return []
            if self._score(height, cand_int, hmed, expected) > \
                    self._score(last[1], last[2], hmed, expected) + COMPETE_MARGIN:
                self.beats.pop()
                self.beats.append([idx, height, cand_int])
                self._update_bpm()
                return [("del", last[0]), ("add", idx)]
            return []

        expected = self._expected(self.beats)
        ok = lo_s <= dt <= hi_s
        if ok and expected is not None:
            ok = INTERVAL_RATIO[0] * expected <= dt <= INTERVAL_RATIO[1] * expected
        if ok:
            self.beats.append([idx, height, dt])
            self.streak = 0
            self._update_bpm()
            return [("add", idx)]

        self.streak += 1
        if self.streak >= SUSPECT_STREAK_RESET:                 # rhythm changed: start over
            return self._restart(idx, height)
        too_long = dt > hi_s or (expected is not None and dt > INTERVAL_RATIO[1] * expected)
        if too_long:                                            # a beat was missed: new reference, no interval
            self.beats.append([idx, height, None])
            return [("add", idx)]
        return []                                               # too short: dropped



# ------------------------------- the whole pipeline -------------------------------
class PpgProcessor:
    """Feed it parsed samples in order; it returns what the website needs.

        proc.push_ppg(count, t_us, ir, red, lost)  -> {"samples": [(count, ir_f, red_f)...],
                                                       "beats": [("add"|"del", count)...]}
        proc.push_acc(ax, ay, az)                  -> (count, dyn_mg, motion_flag)
        proc.snapshot()                            -> dict with status, bpm, spo2, fs, ...

    ir_f / red_f are band-passed, sign-flipped (peak = more blood) and Savitzky-Golay smoothed for
    display, 0 while no contact. A returned sample (idx, ...) is the smoothed value of firmware
    count idx, emitted DISPLAY_DELAY samples after that count arrived (so the first samples of a
    push are for older indexes; a push may return none right after a (re)start).
    Sample index = firmware `count`. Beats are reported about 0.4-0.5 s late (centred windows).
    """

    def __init__(self, fs=DEFAULT_FS):
        self.fs_est = FsEstimator(fs)
        self.reset_all(fs)

    # ---------------- (re)initialisation ----------------
    def reset_all(self, fs=None):
        """Full restart (board reset, long data gap)."""
        fs = fs or self.fs_est.fs
        self.fs_est.reset()
        self.ring = RING_SIZE
        self.raw_ir = np.zeros(self.ring)
        self.raw_red = np.zeros(self.ring)
        self.y_ir = np.zeros(self.ring)       # flipped band-passed IR
        self.y_red = np.zeros(self.ring)
        self.z = np.zeros(self.ring)          # clipped + squared flipped IR (Elgendi input)
        self.zq = deque()                     # last mean_n values of z
        self.zsum = 0.0
        self.bad = np.zeros(self.ring, dtype=bool)   # per-sample "do not trust" flag
        self.block_dead = False
        self.disp_have = 0                    # consecutive band-passed samples since the last stream restart
        self.disp_out = []                    # list the display samples of the current push are appended to
        self.last_idx = None
        self.last_ir = self.last_red = None
        self.contact = False
        self.fbuf = deque()
        self.fsum = 0.0
        self.settle_end = 0
        self.start_idx = 0
        self.sat_until = -1
        self.artifact_until = -1
        self.motion_until = -1
        self.f_mean = 0.0
        self.contact_idx = 0
        self.status = STATUS_NO_CONTACT
        self.bpm_view = (None, False)         # (value, greyed-out)
        self.spo2_view = (None, False)
        self.acc_hist = deque(maxlen=ACC_BASE_N)
        self.dyn_mg = 0.0
        self.amp_ring = deque()
        self.amp_med = 0.0
        self.in_block = False
        self.block_start = 0
        self.block_max = 0.0
        self.block_idx = 0
        self.tracker = BeatTracker()
        self.beat_events = []
        self.last_good_bpm = None             # (value, idx)
        self.last_good_spo2 = None            # (value, idx)
        self.spo2_hist = deque(maxlen=SPO2_MEDIAN_N)
        self.spo2 = None
        self.next_spo2_idx = 0
        self.next_q_idx = 0
        self.q_fails = 0
        self.q_known = False
        self.poor = False
        self.ac_score = None
        self.perfusion = None
        self._set_fs(fs)
        self._reset_filters()

    def _set_fs(self, fs):
        self.fs = float(fs)
        self.fn = max(2, int(round(CONTACT_AVG_S * fs)))
        self.w1 = max(1, int(round(ELG_W1_S * fs)))
        self.h1 = self.w1 // 2
        self.h2 = int(round(ELG_W2_S * fs / 2.0))
        self.mean_n = int(round(ELG_MEAN_S * fs))
        self.max_block = int(round(ELG_MAX_BLOCK_S * fs))
        self.amp_n = int(round(AMP_MEDIAN_S * fs))

    def _reset_filters(self):
        self.bp_ir = StreamingBandpass(self.fs)
        self.bp_red = StreamingBandpass(self.fs)

    def _restart_stream(self, next_idx):
        """Long gap in the data: forget the filter and the beats, keep the rest."""
        self._flush_display()
        self.disp_have = 0
        self.start_idx = next_idx
        self.contact = False
        self.fbuf.clear()
        self.fsum = 0.0
        self.in_block = False
        self.tracker.reset()
        self.last_ir = self.last_red = None
        self.amp_ring.clear()
        self.spo2_hist.clear()
        self.spo2 = None
        self.poor = False
        self.q_fails = 0

    # ---------------- inputs ----------------
    def push_ppg(self, count, t_us, ir, red, lost=0):
        if self.last_idx is not None and count <= self.last_idx:
            self.reset_all()                      # count went backwards = board reset
        out = {"samples": [], "beats": []}
        self.beat_events = out["beats"]
        self.disp_out = out["samples"]
        est = self.fs_est.update(count, t_us)
        if abs(est - self.fs) / self.fs > FS_REDESIGN_FRAC:
            self._set_fs(est)
            self.bp_ir.set_fs(est)
            self.bp_red.set_fs(est)
        if lost > 0 and self.last_ir is not None:
            if lost <= MAX_INTERP_SAMPLES:
                for k in range(1, lost + 1):      # fill the hole by linear interpolation
                    a = k / (lost + 1.0)
                    self._step(count - lost - 1 + k,
                               self.last_ir + a * (ir - self.last_ir),
                               self.last_red + a * (red - self.last_red), out)
            else:
                self._restart_stream(count)
        self._step(count, ir, red, out)
        self.last_ir, self.last_red = ir, red
        return out

    def push_acc(self, ax, ay, az):
        """Accelerometer sample (mg). Returns (sample_index, dynamic_mg, motion_flag).
        dynamic = | |a| - median(|a| over the last ~5 s) |  (0 while the history is too short)."""
        mag = float(np.sqrt(float(ax) ** 2 + float(ay) ** 2 + float(az) ** 2))
        self.acc_hist.append(mag)
        if len(self.acc_hist) >= ACC_MIN_N:
            self.dyn_mg = abs(mag - float(np.median(self.acc_hist)))
        else:
            self.dyn_mg = 0.0
        idx = self.last_idx if self.last_idx is not None else 0
        if self.dyn_mg > MOTION_THRESH_MG:
            if idx > self.motion_until:                 # new motion episode: also mark the last 0.5 s
                for j in range(max(self.start_idx, idx - int(0.5 * self.fs)), idx + 1):
                    self.bad[j % self.ring] = True
            self.motion_until = idx + int(round(MOTION_HOLDOFF_S * self.fs))
        return idx, self.dyn_mg, idx <= self.motion_until

    # ---------------- per-sample work ----------------
    def _win(self, arr, a, b):
        """Ring values for sample indexes a..b (inclusive)."""
        return arr[np.arange(a, b + 1) % self.ring]

    def _base(self):
        """First sample index whose data is valid for the current contact-on episode."""
        return max(self.start_idx, self.contact_idx)

    def _step(self, idx, ir, red, out):
        r = self.ring
        i = idx % r
        fs = self.fs
        if self.last_idx is not None and idx != self.last_idx + 1:
            self._restart_stream(idx)
        self.last_idx = idx
        self.raw_ir[i], self.raw_red[i] = ir, red

        # --- saturation / zero samples ---
        if ir >= ADC_MAX or red >= ADC_MAX or ir <= 0 or red <= 0:
            self.sat_until = idx + int(round(1.0 * fs))

        # --- contact detection with hysteresis (mean IR over 0.5 s) ---
        self.fbuf.append(ir)
        self.fsum += ir
        if len(self.fbuf) > self.fn:
            self.fsum -= self.fbuf.popleft()
        self.f_mean = self.fsum / len(self.fbuf)
        full = len(self.fbuf) >= self.fn
        if not self.contact and full and self.f_mean > CONTACT_ON_IR:
            self.contact = True
            self.contact_idx = idx
            self.settle_end = idx + int(round(SETTLE_S * fs))
            self.bp_ir.reset()
            self.bp_red.reset()
            self.tracker.reset()
            self.in_block = False
            self.zq.clear()
            self.zsum = 0.0
            self.amp_ring.clear()
            self.spo2_hist.clear()
            self.spo2 = None
            self.q_fails, self.poor = 0, False
            self.next_spo2_idx = self.settle_end + int(SPO2_MIN_S * fs)
            self.next_q_idx = self.settle_end + int(QUALITY_MIN_S * fs)
            self.q_known = False
        elif self.contact and self.f_mean < CONTACT_OFF_IR:
            self.contact = False
            self.in_block = False
            self.tracker.reset()
            self.spo2_hist.clear()
            self.spo2 = None
            self.q_fails, self.poor = 0, False

        # --- band-pass (causal, state kept) + flip so that peak = more blood ---
        if self.contact:
            yi = -self.bp_ir.process(ir)
            yr = -self.bp_red.process(red)
        else:
            yi = yr = 0.0
        self.y_ir[i], self.y_red[i] = yi, yr
        self.z[i] = yi * yi if yi > 0 else 0.0        # Elgendi: clip negative part, square

        # --- amplitude gate: sudden huge filtered amplitude = artifact ---
        if self.contact and idx >= self.settle_end:
            a = abs(yi)
            if len(self.amp_ring) >= int(AMP_MIN_S * fs) and self.amp_med > 0 \
                    and a > AMP_GATE * self.amp_med:
                self.artifact_until = idx + int(round(ARTIFACT_HOLD_S * fs))
            self.amp_ring.append(a)
            if len(self.amp_ring) > self.amp_n:
                self.amp_ring.popleft()
            if idx % 26 == 0 and len(self.amp_ring) >= int(AMP_MIN_S * fs):
                self.amp_med = float(np.median(self.amp_ring))

        # per-sample "do not trust" flag (push_acc may also set it for the last 0.3 s afterwards)
        self.bad[i] = idx <= self.sat_until or idx <= self.artifact_until or idx <= self.motion_until

        self.disp_have += 1
        self._emit_display(idx)
        if self.contact:
            self._detect_beats(idx)
            self._periodic_tasks(idx)
        self._update_views(idx)


    # ---------------- display path: Savitzky-Golay smoothing of the plotted signal ----------------
    def _emit_display(self, idx):
        """Emit the smoothed sample for index idx - DISPLAY_DELAY (needs DISPLAY_N samples)."""
        if self.disp_have < DISPLAY_N:
            return
        w_ir = self._win(self.y_ir, idx - DISPLAY_N + 1, idx)
        w_red = self._win(self.y_red, idx - DISPLAY_N + 1, idx)
        self.disp_out.append((idx - DISPLAY_DELAY, float(np.dot(SG_KERNEL_IR, w_ir)),
                              float(np.dot(SG_KERNEL_RED, w_red))))

    def _flush_display(self):
        """Before a data gap: emit the last DISPLAY_DELAY samples, the right edge padded with the
        last value, so the plotted trace is not cut DISPLAY_DELAY samples before the gap."""
        if self.last_idx is None or self.disp_have < DISPLAY_N:
            return
        idx = self.last_idx
        w_ir = self._win(self.y_ir, idx - DISPLAY_N + 1, idx)
        w_red = self._win(self.y_red, idx - DISPLAY_N + 1, idx)
        for k in range(1, DISPLAY_DELAY + 1):
            a = np.concatenate([w_ir[k:], np.full(k, w_ir[-1])])
            b = np.concatenate([w_red[k:], np.full(k, w_red[-1])])
            self.disp_out.append((idx - DISPLAY_DELAY + k, float(np.dot(SG_KERNEL_IR, a)),
                                  float(np.dot(SG_KERNEL_RED, b))))

    # ---------------- Elgendi two moving averages (centred windows) ----------------
    def _detect_beats(self, idx):
        r = self.ring
        zv = self.z[idx % r]
        self.zq.append(zv)
        self.zsum += zv
        if len(self.zq) > self.mean_n:
            self.zsum -= self.zq.popleft()
        c = idx - self.h2                                   # the window centre lags by half of W2
        if c - self.h2 < self._base():
            return                                          # window not fully inside valid data yet
        ma_beat = float(np.mean(self._win(self.z, c - self.h2, c + self.h2)))
        ma_peak = float(np.mean(self._win(self.z, c - self.h1, c + self.h1)))
        thr = ma_beat + ELG_BETA * self.zsum / len(self.zq)
        if ma_peak > thr:
            if self.in_block:
                if c - self.block_start > self.max_block:   # far too long: not a pulse
                    self.in_block = False
                    self.block_dead = True
            elif not self.block_dead:
                self.in_block = True
                self.block_start = c
        else:
            self.block_dead = False
            if self.in_block:
                self.in_block = False
                a, b = self.block_start, c - 1
                if b - a + 1 >= self.w1 and idx >= self.settle_end:   # block must last >= W1
                    self._candidate(a, b)

    def _candidate(self, a, b):
        if bool(np.any(self._win(self.bad, a, b))):
            return                                          # motion / saturation / artifact: no beats
        ys = self._win(self.y_ir, a, b)
        k = int(np.argmax(ys))
        if ys[k] <= 0:
            return
        self.beat_events.extend(self.tracker.add(a + k, float(ys[k]), self.fs))

    # ---------------- 1 Hz tasks: signal quality + SpO2 (UNCALIBRATED) ----------------
    def _periodic_tasks(self, idx):
        fs = self.fs
        if idx >= self.next_q_idx:
            self.next_q_idx = idx + int(QUALITY_STEP_S * fs)
            self._quality(idx)
        if idx >= self.next_spo2_idx:
            self.next_spo2_idx = idx + int(SPO2_STEP_S * fs)
            self._spo2(idx)

    def _quality(self, idx):
        n = int(QUALITY_WINDOW_S * self.fs)
        a = max(idx - n + 1, self._base(), self.settle_end)
        if idx - a + 1 < int(QUALITY_MIN_S * self.fs):
            return
        if bool(np.any(self._win(self.bad, a, idx))):
            return                                          # judged again when the window is clean
        x = self._win(self.y_ir, a, idx)
        x = x - np.mean(x)
        e0 = float(np.dot(x, x))
        dc = float(np.mean(self._win(self.raw_ir, a, idx)))
        self.perfusion = 100.0 * float(np.percentile(x, 95) - np.percentile(x, 5)) / dc if dc > 0 else 0.0
        if e0 <= 0:
            self.ac_score = 0.0
        else:
            lo, hi = int(AC_LAG_S[0] * self.fs), min(int(AC_LAG_S[1] * self.fs), len(x) // 2)
            ac = np.correlate(x, x, mode="full")[len(x) - 1:] / e0
            self.ac_score = float(np.max(ac[lo:hi + 1]))
        self.q_known = True
        if self.ac_score >= AC_MIN_SCORE and self.perfusion >= PERFUSION_MIN_PCT:
            self.q_fails, self.poor = 0, False
        else:
            self.q_fails += 1
            self.poor = self.q_fails >= POOR_AFTER_FAILS

    def _spo2(self, idx):
        n = int(SPO2_WINDOW_S * self.fs)
        a = max(idx - n + 1, self.settle_end)
        if idx - a + 1 < int(SPO2_MIN_S * self.fs):
            return
        if bool(np.any(self._win(self.bad, a, idx))):
            return
        dc_i = float(np.mean(self._win(self.raw_ir, a, idx)))
        dc_r = float(np.mean(self._win(self.raw_red, a, idx)))
        ac_i = float(np.std(self._win(self.y_ir, a, idx)))
        ac_r = float(np.std(self._win(self.y_red, a, idx)))
        if dc_i <= 0 or dc_r <= 0 or ac_i <= 0:
            return
        ratio = (ac_r / dc_r) / (ac_i / dc_i)               # ratio of ratios R
        self.spo2_hist.append(float(np.clip(110.0 - 25.0 * ratio, 0.0, 100.0)))   # placeholder formula
        self.spo2 = float(np.median(self.spo2_hist))


    # ---------------- status + what the UI shows ----------------
    def _update_views(self, idx):
        fs = self.fs
        if not self.contact:
            self.status = STATUS_NO_CONTACT
            self.last_good_bpm = self.last_good_spo2 = None
            self.bpm_view = self.spo2_view = (None, False)
            return
        if idx <= self.sat_until:
            self.status = STATUS_SATURATED
        elif idx < self.settle_end or not self.q_known:
            self.status = STATUS_SETTLING          # warm-up, then until the first quality check ran
        elif idx <= self.motion_until or idx <= self.artifact_until:
            self.status = STATUS_MOTION
        elif self.poor:
            self.status = STATUS_POOR
        else:
            self.status = STATUS_GOOD

        hold = int(HOLD_LAST_GOOD_S * fs)
        beats = self.tracker.beats
        fresh = bool(beats) and (idx - beats[-1][0]) <= 3.0 * fs
        bpm = self.tracker.bpm_s if self.tracker.raw_bpm() is not None else None
        if self.status == STATUS_GOOD and fresh and bpm:
            self.last_good_bpm = (float(bpm), idx)
        if self.status == STATUS_GOOD and self.spo2 is not None:
            self.last_good_spo2 = (self.spo2, idx)
        self.bpm_view = self._held(self.last_good_bpm, idx, hold)
        self.spo2_view = self._held(self.last_good_spo2, idx, hold)

    @staticmethod
    def _held(good, idx, hold):
        """Last good value; shown greyed out (True) once it is no longer being updated."""
        if good is None or idx - good[1] > hold:
            return (None, False)
        return (good[0], idx - good[1] > 1)

    def snapshot(self):
        bpm, bpm_grey = self.bpm_view
        sp, sp_grey = self.spo2_view
        return {
            "status": self.status,
            "bpm": None if bpm is None else round(bpm, 1), "bpm_grey": bpm_grey,
            "spo2": None if sp is None else round(sp, 1), "spo2_grey": sp_grey,
            "fs": round(self.fs, 2), "contact": self.contact, "ir_dc": round(self.f_mean),
            "dyn_mg": round(self.dyn_mg, 1),
            "motion": self.last_idx is not None and self.last_idx <= self.motion_until,
            "perfusion_pct": None if self.perfusion is None else round(self.perfusion, 3),
            "ac_score": None if self.ac_score is None else round(self.ac_score, 2),
            "intervals": self.tracker.n_intervals(),
        }

