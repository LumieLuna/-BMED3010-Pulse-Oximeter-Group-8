/* PPG live monitor - plain JavaScript, no libraries, no network access except the local WebSocket.
 *
 * Data comes from server.py over /ws: band-passed, sign-flipped and Savitzky-Golay smoothed (display
 * path, dsp.py) IR and Red samples (peak = more blood), beat events, accelerometer rows and a "stat"
 * object (status, BPM, SpO2 (UNCALIBRATED), spo2_tier (W7 results status), rates...; the server still sends a battery field and the
 * rate fields, the page ignores them). Sample index = firmware `count` = the time base (index / fs).
 * Traces are drawn as smooth quadratic curves (see drawTrace).
 *
 * Smooth scrolling: data arrives in bursts, so the picture is NOT drawn up to "the newest sample".
 * A display clock estimates which sample index belongs to "now" and runs DELAY_S behind it, so
 * the trace moves continuously at the screen refresh rate (requestAnimationFrame). The newest
 * displayed sample is at the RIGHT edge; older samples move to the left.
 */
"use strict";
(function () {
  const WINDOW_S = 10;          // visible time span
  const DELAY_S = 0.3;          // display delay = buffer against bursty delivery
  const RING = 2048;            // samples kept per channel (about 19 s)
  const ACC_KEEP_S = 14;
  // Dark industrial theme (keep in sync with style.css): IR = cyan, Motion = amber. The Red channel is
  // still received and stored (S.red, used by the backend for SpO2) but it is NOT drawn (W4d).
  const COL = { ir: "#22d3ee", red: "#ff3b3b", mov: "#ffc233", axes: ["#c792ea", "#5eead4", "#fda4af"],
                motion: "rgba(255,176,32,0.22)", grid: "#1b252d", axis: "#4a5966", text: "#a9b6c2",
                bg: "#0c1014", note: "rgba(230,237,243,.55)", thresh: "#ffb020" };
  const FONT = "'Share Tech Mono', 'Cascadia Mono', Consolas, monospace";   // same stack as style.css (small text)
  const TICK_FAMILY = FONT;   // axis labels: Share Tech Mono has clearly different 0 / O / 5 / S / 8 / B
  // Canvas text size in CSS px (axis labels, notes): follows the viewport height like the DOM text in style.css
  const fontPx = () => Math.max(13, Math.min(24, Math.round(Math.min(innerHeight * 0.024, innerWidth * 0.0135))));
  const $ = (id) => document.getElementById(id);

  // ------------------------------------------------------------------ state
  const S = {
    fs: 104, speed: 1, mode: "", motionThresh: 100,
    ids: new Float64Array(RING).fill(-1), ir: new Float32Array(RING), red: new Float32Array(RING),
    lastIdx: -1, est: 0, clockOk: false, disp: -1,
    beats: new Set(), acc: [], stat: null, wsOk: false, everOpen: false, showAxes: false,
  };
  const rate = () => S.fs * S.speed;                      // samples per wall-clock second

  function clearData() {
    S.ids.fill(-1); S.beats.clear(); S.acc.length = 0;
    S.lastIdx = -1; S.clockOk = false; S.disp = -1;
  }

  function pushSamples(idx, ir, red) {
    for (let k = 0; k < idx.length; k++) {
      const i = idx[k];
      if (S.lastIdx >= 0 && i < S.lastIdx - 500) clearData();   // board reset / replay restart
      const slot = i % RING;
      S.ids[slot] = i; S.ir[slot] = ir[k]; S.red[slot] = red[k];
      if (i > S.lastIdx) S.lastIdx = i;
    }
    if (idx.length) {
      // clock: (idx - rate * arrival time) is largest when nothing was delayed: rise fast, fall slowly
      const v = S.lastIdx - rate() * performance.now() / 1000;
      if (!S.clockOk) { S.est = v; S.clockOk = true; }
      else S.est += (v > S.est ? 0.1 : 0.002) * (v - S.est);
    }
  }

  function pushBeats(list) {
    for (const b of list) { if (b[0] === "add") S.beats.add(b[1]); else S.beats.delete(b[1]); }
    for (const i of S.beats) if (i < S.lastIdx - RING) S.beats.delete(i);
  }

  function pushAcc(rows) {
    for (const r of rows) S.acc.push(r);
    const minIdx = S.lastIdx - ACC_KEEP_S * S.fs;
    while (S.acc.length && S.acc[0][0] < minIdx) S.acc.shift();
  }

  // ------------------------------------------------------------------ cards
  // Formal telemetry wording (W4c). The words come from dsp.py / server.py; colour AND text are shown.
  const STATUS = {
    "STABLE": ["green", "Pulse waveform stable"],
    "ACQUIRING": ["amber", "Acquiring signal: filter stabilising (about 3 s)"],
    "MOTION ARTIFACT": ["red", "Motion artifact detected: BPM / SpO2 on hold"],
    "WEAK SIGNAL": ["amber", "Weak or irregular pulse: minimise movement, adjust sensor pressure"],
    "SATURATED": ["red", "Sensor saturated: reduce LED current"],
    "NO CONTACT": ["grey", "No skin contact: seat the sensor on the forehead above the right eyebrow"],
    "DISCONNECTED": ["grey", "No telemetry received from the board"],
    "RECONNECTING": ["amber", "Re-establishing Bluetooth link..."],
  };

  // W7 SpO2 results status (card 03). The tier name comes from server.py (stat.spo2_tier, one rule for the page
  // and the OLED): 98-100 NORMAL, 95-97 INSUFFICIENT, 92-94 DECREASED, 88-91 LOW (HYPOXIA), < 88 CRITICAL.
  // null = no valid SpO2 reading (NO CONTACT / MOTION / ACQUIRING / DISCONNECTED ...) -> grey "-- NO READING".
  // [colour class, label, note, data-tier]. Visual only. SpO2 is the UNCALIBRATED placeholder value.
  const TIER = {
    "NORMAL": ["green", "NORMAL", "Normal oxygen levels; no action needed", "normal"],
    "INSUFFICIENT": ["yellow", "INSUFFICIENT", "Low risk; tolerable, monitor / consult doctor", "insufficient"],
    "DECREASED": ["orange", "DECREASED", "Medium risk; intervention needed", "decreased"],
    "LOW": ["red", "LOW (HYPOXIA)", "High risk; immediate medical attention", "low"],
    "CRITICAL": ["red", "CRITICAL", "Severe hypoxia; immediate medical attention", "critical"],
  };
  const TIER_NONE = ["grey", "-- NO READING", "SpO2 unavailable: no valid reading", "none"];

  function setText(el, text) { if (el.textContent !== text) el.textContent = text; }
  function setGrey(el, grey) { el.classList.toggle("grey-out", !!grey); }

  // force = true only from the browser test (window.__ppgUpdateCards): it sets S.freeze so the live WebSocket
  // data does not overwrite a injected fake stat while the test reads the DOM / takes a screenshot.
  function updateCards(st, force) {
    if (S.freeze && !force) return;
    S.stat = st;
    // heart rate
    if (st.bpm == null) {
      setText($("bpm"), "--"); setGrey($("bpm"), false);
      setText($("bpmSub"), st.status === "STABLE" || st.status === "ACQUIRING" ? "acquiring beat intervals" : "heart rate unavailable");
    } else {
      setText($("bpm"), String(Math.round(st.bpm))); setGrey($("bpm"), st.bpm_grey);
      setText($("bpmSub"), st.bpm_grey ? "on hold: last valid value" : "median of recent beat intervals");
    }
    // SpO2 (UNCALIBRATED)
    if (st.spo2 == null) { setText($("spo2"), "--"); setGrey($("spo2"), false); }
    else { setText($("spo2"), String(Math.round(st.spo2))); setGrey($("spo2"), st.spo2_grey); }
    // SpO2 results status (colour AND text AND note); pulses red below 92 % (CSS, data-tier low / critical)
    const tr = TIER[st.spo2_tier] || TIER_NONE;
    setText($("tier"), tr[1]);
    $("tier").className = "t-" + tr[0];
    $("tierDot").className = "dot " + tr[0];
    setText($("tierSub"), tr[2]);
    if ($("tierCard").dataset.tier !== tr[3]) $("tierCard").dataset.tier = tr[3];
    // status (colour AND text)
    const m = STATUS[st.status] || ["grey", ""];
    setText($("status"), st.status);
    $("status").className = "t-" + m[0];
    $("statusDot").className = "dot " + m[0];
    let sub = m[1];
    if (st.status === "STABLE" && st.perfusion_pct != null) sub += " (AC/DC " + st.perfusion_pct.toFixed(2) + " %)";
    setText($("statusSub"), sub);
    // source chip + banner (no battery card and no sampling-rate card: the rates stay in the server console)
    const chip = $("source");
    if (st.mode === "replay") { setText(chip, "REPLAY (not live)"); chip.className = "chip replay"; }
    else { setText(chip, st.link === "connected" ? "LIVE (Bluetooth)" : "Bluetooth: " + st.link_text); chip.className = "chip live"; }
    updateBanner();
  }

  function updateBanner() {
    const el = $("banner"), st = S.stat;
    let msg = "", cls = "banner";
    if (!S.wsOk) { msg = S.everOpen ? "Link to the local server lost. Reconnecting..." : "Connecting to the local server..."; }
    else if (st && (st.status === "DISCONNECTED" || st.status === "RECONNECTING")) {
      msg = st.mode === "replay" ? "No telemetry: the replay has finished or stopped."
        : "No telemetry from the board (" + st.link_text + "). Verify power and Bluetooth range. Values suppressed.";
      if (st.status === "RECONNECTING") cls += " amber";
    }
    if (msg) { setText(el, msg); el.className = cls; } else el.className = "banner hidden";
  }

  // ------------------------------------------------------------------ WebSocket
  let ws = null, retryTimer = null;
  function connect() {
    ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws");
    ws.onopen = () => { S.wsOk = true; S.everOpen = true; updateBanner(); };
    ws.onclose = () => {
      S.wsOk = false; updateBanner();
      clearTimeout(retryTimer); retryTimer = setTimeout(connect, 1000);
    };
    ws.onerror = () => { try { ws.close(); } catch (e) { /* ignore */ } };
    ws.onmessage = (ev) => {
      let m; try { m = JSON.parse(ev.data); } catch (e) { return; }
      if (m.type === "hello") {
        clearData();
        S.fs = m.cfg.fs || 104; S.speed = m.cfg.speed || 1; S.mode = m.cfg.mode;
        S.motionThresh = m.cfg.motion_thresh_mg || 100;
        pushSamples(m.hist.idx, m.hist.ir, m.hist.red);
        pushBeats(m.hist.beats.map((i) => ["add", i]));
        pushAcc(m.hist.acc);
        updateCards(m.stat);
      } else if (m.type === "data") {
        if (m.stat && m.stat.fs) S.fs = m.stat.fs;
        pushSamples(m.idx, m.ir, m.red);
        pushBeats(m.beats);
        pushAcc(m.acc);
        updateCards(m.stat);
      }
    };
  }


  // ------------------------------------------------------------------ charts
  function niceTicks(lo, hi, n) {
    const span = Math.max(hi - lo, 1e-9), raw = span / n, mag = Math.pow(10, Math.floor(Math.log10(raw)));
    const step = [1, 2, 2.5, 5, 10].map((k) => k * mag).find((s) => s >= raw) || 10 * mag;
    const out = [];
    for (let v = Math.ceil(lo / step) * step; v <= hi + step * 1e-6; v += step) out.push(Math.abs(v) < step * 1e-6 ? 0 : v);
    return { ticks: out, step: step };
  }
  function fmtTick(v, step) {
    return step >= 1 ? String(Math.round(v)) : v.toFixed(Math.min(3, Math.ceil(-Math.log10(step))));
  }

  class Chart {
    // pulse = true: IR chart: no horizontal grid lines at all (in particular no line at 0), only
    // short tick marks + labels on the y axis, so the waveform sits on a clean background
    constructor(id, minSpan, pulse) {
      this.cv = $(id); this.ctx = this.cv.getContext("2d");
      this.pulse = !!pulse; this.minSpan = minSpan; this.lo = -minSpan / 2; this.hi = minSpan / 2; this.w = 0; this.h = 0;
      new ResizeObserver(() => this.resize()).observe(this.cv.parentElement);
      this.resize();
    }
    resize() {
      const r = this.cv.parentElement.getBoundingClientRect(), dpr = window.devicePixelRatio || 1;
      this.w = Math.max(10, r.width); this.h = Math.max(10, r.height);
      this.cv.width = Math.round(this.w * dpr); this.cv.height = Math.round(this.h * dpr);
      this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    }
    // ease the y range: grow quickly, shrink slowly (the trace never jumps)
    ease(tlo, thi, dt) {
      const mid = (tlo + thi) / 2, span = Math.max(thi - tlo, this.minSpan);
      tlo = mid - span / 2; thi = mid + span / 2;
      const kLo = 1 - Math.exp(-dt / (tlo < this.lo ? 0.12 : 1.5));
      const kHi = 1 - Math.exp(-dt / (thi > this.hi ? 0.12 : 1.5));
      this.lo += (tlo - this.lo) * kLo;
      this.hi += (thi - this.hi) * kHi;
    }
    begin(disp) {
      const c = this.ctx, w = this.w, h = this.h;
      c.clearRect(0, 0, w, h);
      // plot margins in CSS px; they grow with the text size (left: room for 6 characters of tick label)
      const fz = this.fz = fontPx();
      this.x0 = Math.round(fz * 4.4) + 12; this.x1 = w - 12; this.y0 = Math.round(fz * 0.5); this.y1 = h - (fz + 9);
      this.pw = this.x1 - this.x0; this.pxs = this.pw / (WINDOW_S * S.fs);
      this.X = (idx) => this.x1 - (disp - idx) * this.pxs;
      this.Y = (v) => this.y1 - (v - this.lo) / (this.hi - this.lo) * (this.y1 - this.y0);
      c.font = fz + "px " + TICK_FAMILY; c.lineWidth = 1;
      // fixed vertical grid, one line per second, labelled every 2 s
      c.textAlign = "center"; c.textBaseline = "top";
      for (let k = 0; k <= WINDOW_S; k++) {
        const x = Math.round(this.x1 - k * this.pw / WINDOW_S) + 0.5;
        c.strokeStyle = COL.grid; c.beginPath(); c.moveTo(x, this.y0); c.lineTo(x, this.y1); c.stroke();
        if (k % 2 === 0) {
          c.fillStyle = COL.text;
          c.textAlign = k === 0 ? "right" : "center";          // keep "newest" inside the canvas
          c.fillText(k === 0 ? "newest" : "\u2212" + k + " s", k === 0 ? x + 4 : x, this.y1 + 4);
          c.textAlign = "center";
        }
      }
      // y grid + labels (fewer ticks when the plot is short, so the bigger labels do not collide)
      const t = niceTicks(this.lo, this.hi, (this.y1 - this.y0) < fz * 9 ? 3 : 4);
      c.textAlign = "right"; c.textBaseline = "middle";
      for (const v of t.ticks) {
        const y = Math.round(this.Y(v)) + 0.5;
        if (this.pulse) {                                    // tick mark only: no grid line, no zero line
          c.strokeStyle = COL.axis; c.beginPath(); c.moveTo(this.x0, y); c.lineTo(this.x0 + 4, y); c.stroke();
        } else {
          c.strokeStyle = v === 0 ? COL.axis : COL.grid; c.beginPath(); c.moveTo(this.x0, y); c.lineTo(this.x1, y); c.stroke();
        }
        c.fillStyle = COL.text; c.fillText(fmtTick(v, t.step), this.x0 - 6, y);
      }
      c.strokeStyle = COL.axis; c.strokeRect(this.x0 + 0.5, this.y0 + 0.5, this.pw, this.y1 - this.y0);
      c.save(); c.beginPath(); c.rect(this.x0, this.y0, this.pw, this.y1 - this.y0); c.clip();
    }
    end() { this.ctx.restore(); }
    note(text) {
      const c = this.ctx; c.save(); c.font = Math.round(this.fz * 1.7) + "px " + FONT; c.fillStyle = COL.note;
      c.textAlign = "center"; c.textBaseline = "middle";
      c.fillText(text, (this.x0 + this.x1) / 2, (this.y0 + this.y1) / 2); c.restore();
    }
  }

  const chIr = new Chart("cIr", 40, true), chMov = new Chart("cMov", 60, false);   // no Red chart (W4d)


  // value at integer sample index (NaN when missing)
  function val(arr, i) { const s = ((i % RING) + RING) % RING; return S.ids[s] === i ? arr[s] : NaN; }

  function drawTrace(ch, arr, color, disp, dt) {
    const first = Math.ceil(disp - WINDOW_S * S.fs), last = Math.floor(disp);
    let mn = Infinity, mx = -Infinity;
    for (let i = first; i <= last; i++) { const v = val(arr, i); if (v === v) { if (v < mn) mn = v; if (v > mx) mx = v; } }
    if (mn <= mx) { const pad = (mx - mn) * 0.12; ch.ease(mn - pad, mx + pad, dt); } else ch.ease(-1, 1, dt);
    ch.begin(disp);
    const c = ch.ctx; c.strokeStyle = color; c.lineWidth = 1.8; c.lineJoin = "round"; c.lineCap = "round"; c.beginPath();
    // Smooth curve instead of point-to-point segments: quadratic Bezier through the MIDPOINTS of
    // consecutive samples, using each sample as the control point (continuous slope, passes within
    // a fraction of a pixel of the data). A run is a stretch of consecutive samples without a gap.
    let px = 0, py = 0, n = 0;                                // previous point and number of points in this run
    const endRun = () => { if (n >= 2) c.lineTo(px, py); n = 0; };
    for (let i = first; i <= last; i++) {
      const v = val(arr, i);
      if (v !== v) { endRun(); continue; }
      const x = ch.X(i), y = ch.Y(v);
      if (n === 0) c.moveTo(x, y);
      else if (n === 1) c.lineTo((px + x) / 2, (py + y) / 2);
      else c.quadraticCurveTo(px, py, (px + x) / 2, (py + y) / 2);
      px = x; py = y; n++;
    }
    const a = val(arr, last), b = val(arr, last + 1);       // run the line exactly to the display position
    if (n >= 2 && a === a && b === b) { c.quadraticCurveTo(px, py, ch.x1, ch.Y(a + (b - a) * (disp - last))); n = 0; }
    else endRun();
    c.stroke();
    // detected beats (small dots on the trace)
    c.fillStyle = color; c.strokeStyle = COL.bg; c.lineWidth = 1.5;
    for (const bi of S.beats) {
      if (bi < first || bi > last) continue;
      const v = val(arr, bi); if (v !== v) continue;
      c.beginPath(); c.arc(ch.X(bi), ch.Y(v), 4, 0, 6.2832); c.fill(); c.stroke();
    }
    const st = S.stat ? S.stat.status : "";
    if (S.lastIdx < 0) ch.note("waiting for data...");
    else if (st === "NO CONTACT" || st === "DISCONNECTED" || st === "RECONNECTING") ch.note(st.toLowerCase());
    ch.end();
  }

  function median(a) { const s = a.slice().sort((x, y) => x - y); return s.length ? s[s.length >> 1] : 0; }

  function drawMove(ch, disp, dt) {
    const first = disp - WINDOW_S * S.fs, rows = S.acc.filter((r) => r[0] >= first - S.fs && r[0] <= disp + S.fs);
    const axes = S.showAxes ? [1, 2, 3].map((k) => { const m = median(rows.map((r) => r[k])); return rows.map((r) => r[k] - m); }) : [];
    let mn = 0, mx = S.motionThresh * 1.5;
    for (const r of rows) mx = Math.max(mx, r[4] * 1.15);
    for (const a of axes) for (const v of a) { mn = Math.min(mn, v * 1.15); mx = Math.max(mx, v * 1.15); }
    ch.ease(mn, mx, dt);
    ch.begin(disp);
    const c = ch.ctx;
    // orange shading while the status logic says "motion"
    c.fillStyle = COL.motion;
    for (let j = 0; j < rows.length; j++) {
      if (!rows[j][5]) continue;
      const xa = ch.X(rows[j][0]), xb = j + 1 < rows.length ? ch.X(rows[j + 1][0]) : ch.x1;
      c.fillRect(xa, ch.y0, Math.max(1, xb - xa), ch.y1 - ch.y0);
    }
    // motion threshold line
    c.setLineDash([5, 4]); c.strokeStyle = COL.thresh; c.lineWidth = 1; c.beginPath();
    c.moveTo(ch.x0, ch.Y(S.motionThresh)); c.lineTo(ch.x1, ch.Y(S.motionThresh)); c.stroke(); c.setLineDash([]);
    c.fillStyle = COL.thresh; c.textAlign = "left"; c.textBaseline = "bottom";
    c.fillText("motion threshold " + S.motionThresh + " mg", ch.x0 + 6, ch.Y(S.motionThresh) - 2);
    // optional ax / ay / az deviations (faint)
    axes.forEach((a, n) => {
      c.strokeStyle = COL.axes[n]; c.globalAlpha = 0.45; c.lineWidth = 1; c.beginPath();
      a.forEach((v, j) => { const x = ch.X(rows[j][0]), y = ch.Y(v); if (j) c.lineTo(x, y); else c.moveTo(x, y); });
      c.stroke(); c.globalAlpha = 1;
    });
    // dynamic magnitude: | |a| - median(|a|) |
    c.strokeStyle = COL.mov; c.lineWidth = 1.8; c.lineJoin = "round"; c.beginPath();
    rows.forEach((r, j) => { const x = ch.X(r[0]), y = ch.Y(r[4]); if (j) c.lineTo(x, y); else c.moveTo(x, y); });
    c.stroke();
    if (S.lastIdx >= 0 && !rows.length) ch.note("no accelerometer data");
    ch.end();
  }

  // ------------------------------------------------------------------ frame loop
  const stats = { frames: 0, maxDtMs: 0, slow: 0, jumps: 0, t0: performance.now() };
  window.__ppgStats = stats;                                   // read by the browser test in W4
  let lastT = performance.now();
  function frame(tms) {
    const dt = Math.min(0.25, Math.max(0.001, (tms - lastT) / 1000)); lastT = tms;
    stats.frames++; stats.maxDtMs = Math.max(stats.maxDtMs, dt * 1000); if (dt > 0.05) stats.slow++;
    if (S.clockOk) {
      const r = rate();
      const target = S.est + r * (tms / 1000) - DELAY_S * r;
      if (S.disp < 0 || Math.abs(target - S.disp) > r) {       // far off (start, reset, long stall): jump
        if (S.disp >= 0) stats.jumps++;
        S.disp = Math.min(target, S.lastIdx);
      } else {
        // steer gently: base speed plus a correction that removes the error in about 1 s,
        // limited to +-20 % of the normal speed, so the trace never jerks or runs backwards
        const speed = Math.max(0.8 * r, Math.min(1.2 * r, r + (target - S.disp)));
        S.disp = Math.min(S.disp + speed * dt, S.lastIdx);
      }
    }
    const disp = S.disp >= 0 ? S.disp : 0;
    drawTrace(chIr, S.ir, COL.ir, disp, dt);
    drawMove(chMov, disp, dt);
    requestAnimationFrame(frame);
  }

  // ------------------------------------------------------------------ start
  $("axes").addEventListener("change", (e) => { S.showAxes = e.target.checked; });
  window.__ppg = S;                                            // handy for debugging in the console
  window.__ppgCol = COL;                                       // trace colours (read by the browser test)
  window.__ppgUpdateCards = (st) => updateCards(st, true);     // lets the browser test inject a fake "stat" (W7 tiers)
  window.__ppgCharts = { ir: chIr, mov: chMov };               // read by the browser test (zero-line check)
  connect();
  requestAnimationFrame(frame);
})();

