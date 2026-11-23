"""
Shared strict line parser for the PPG-Logger firmware (used by ppg_capture.py AND web\\server.py).

Lines from the firmware (BLE notifications split them anywhere, so we buffer until '\\n'):
    count,t_us,ir,red\\n              PPG sample          (about 104 per second)
    A,count,ax_mg,ay_mg,az_mg\\n      accelerometer       (about 10 per second)
    B,count,batt_mV,charging\\n       battery (optional; only if the firmware has the battery patch)

Why strict validation: older logs contain corrupted lines (count of 110 million, accel of
108 million). Probable cause (UNVERIFIED): lost BLE notifications glued two half-lines together.
Every line is therefore checked with a regex AND range checks, and the `count` must continue
plausibly from the last good count:
    - a forward jump of at most SMALL_JUMP samples is accepted at once (the gap is counted as lost)
    - anything else (backwards, repeated, or a big jump) is only believed if the NEXT valid line
      continues from it (within CONFIRM_WINDOW counts). Then it is a real board reset (backwards)
      or a long outage (forward). Otherwise the odd line is dropped and counted as a bad line.
    (The plan said "at most +2000 from the last good count"; the two-step rule above is stricter
     for jumps between SMALL_JUMP and 2000 but accepts them after confirmation.)

Events returned by LineParser.feed():
    ("reset",)                                    board restarted (count went backwards); comes BEFORE the ppg event
    ("ppg", count, t_us, ir, red, lost_before)    lost_before = samples missing just before this one
    ("acc", ax_mg, ay_mg, az_mg)
    ("batt", batt_mV, charging)                   charging: 1 yes, 0 no, -1 unknown
"""

import re

ADC_MAX = 262143            # 18-bit full scale
ACC_MAX_MG = 16000          # anything larger is garbage
SMALL_JUMP = 300            # forward count step believed immediately (about 3 s of samples)
FAR_JUMP = 2000             # accel lines whose count is further than this from the PPG count are rejected
CONFIRM_WINDOW = 50         # a suspicious count is confirmed if the next line is within this many counts after it
BATT_MV_RANGE = (2500, 5000)
MAX_BUFFER_BYTES = 4096     # no '\n' for this long -> garbage, throw it away
U32_MAX = 4294967295

PPG_RE = re.compile(r"^(\d{1,10}),(\d{1,10}),(\d{1,7}),(\d{1,7})$")
ACC_RE = re.compile(r"^A,(\d{1,10}),(-?\d{1,6}),(-?\d{1,6}),(-?\d{1,6})$")
BATT_RE = re.compile(r"^B,(\d{1,10}),(\d{1,5}),(-1|0|1)$")


class LineParser:
    def __init__(self):
        self.buf = b""
        self.last_count = None
        self.suspect = None          # count of a rejected, suspicious line (waiting for confirmation)
        self.lost_total = 0
        self.resets = 0
        self.bad_lines = 0
        self.good_lines = 0

    def new_connection(self):
        """Call after a (re)connect: drop a half line. last_count is kept so that samples missed
        while disconnected show up as lost."""
        self.buf = b""

    def feed(self, data: bytes):
        """Add raw bytes, return the list of events for every complete line."""
        events = []
        self.buf += bytes(data)
        while b"\n" in self.buf:
            raw, self.buf = self.buf.split(b"\n", 1)
            raw = raw.strip()
            if raw:
                events.extend(self.parse_line(raw.decode("ascii", errors="ignore")))
        if len(self.buf) > MAX_BUFFER_BYTES:
            self.buf = b""
            self.bad_lines += 1
        return events

    def parse_line(self, line: str):
        line = line.strip()
        m = PPG_RE.match(line)
        if m:
            return self._ppg(*(int(g) for g in m.groups()))
        m = ACC_RE.match(line)
        if m:
            return self._acc(*(int(g) for g in m.groups()))
        m = BATT_RE.match(line)
        if m:
            return self._batt(*(int(g) for g in m.groups()))
        self.bad_lines += 1
        return []

    # ------------------------------------------------------------------
    def _ppg(self, count, t_us, ir, red):
        if count > U32_MAX or t_us > U32_MAX or not (0 < ir <= ADC_MAX) or not (0 < red <= ADC_MAX):
            self.bad_lines += 1
            return []

        events = []
        lost = 0
        last = self.last_count
        if last is not None:
            d = count - last
            if 1 <= d <= SMALL_JUMP + 1:
                lost = d - 1                               # normal (d == 1) or small gap
                self.suspect = None
            elif self.suspect is not None and 0 < count - self.suspect <= CONFIRM_WINDOW:
                # the previous (rejected) line and this one agree with each other: believe them
                if self.suspect <= last:
                    events.append(("reset",))
                    self.resets += 1
                else:
                    lost = count - last - 1                # long outage; the dropped line counts as lost
                self.suspect = None
            else:
                self.suspect = count
                self.bad_lines += 1
                return []
        self.last_count = count
        self.lost_total += lost
        self.good_lines += 1
        events.append(("ppg", count, t_us, ir, red, lost))
        return events

    def _acc(self, count, ax, ay, az):
        if max(abs(ax), abs(ay), abs(az)) > ACC_MAX_MG:
            self.bad_lines += 1
            return []
        # "count" in an A line = PPG samples sent so far: it must be near the PPG count
        if self.last_count is not None and abs(count - self.last_count) > FAR_JUMP:
            self.bad_lines += 1
            return []
        self.good_lines += 1
        return [("acc", ax, ay, az)]

    def _batt(self, count, mv, charging):
        if not (BATT_MV_RANGE[0] <= mv <= BATT_MV_RANGE[1]):
            self.bad_lines += 1
            return []
        self.good_lines += 1
        return [("batt", mv, charging)]


# Approximate single-cell LiPo resting voltage -> % table, copied from
# "Erica battery test\battery_monitor.py" (only a rough guide).
LIPO_TABLE = [
    (4.20, 100), (4.15, 95), (4.11, 90), (4.08, 85), (4.02, 80),
    (3.98, 70), (3.92, 60), (3.87, 50), (3.82, 40), (3.79, 30),
    (3.77, 20), (3.74, 15), (3.68, 10), (3.45, 5), (3.00, 0),
]


def battery_percent(volts: float) -> int:
    if volts >= LIPO_TABLE[0][0]:
        return 100
    if volts <= LIPO_TABLE[-1][0]:
        return 0
    for (v_hi, p_hi), (v_lo, p_lo) in zip(LIPO_TABLE, LIPO_TABLE[1:]):
        if v_lo <= volts <= v_hi:
            return round(p_lo + (volts - v_lo) / (v_hi - v_lo) * (p_hi - p_lo))
    return 0

