"""
Browser test of the website (needs Microsoft Edge or Chrome; only the already installed
`websockets` package is used). Starts server.py in replay mode, starts a headless browser, drives
it over the DevTools protocol and checks: no console errors / exceptions, the 4 cards (01 HEART RATE,
02 SPO2 UNCALIBRATED, 03 RESULTS STATUS, 04 SIGNAL STATUS) fill in with the
formal status words (no sampling-rate card, no help button / dialog), the W7 results-status card 03 shows the
five SpO2 tiers (green / yellow / orange / red / pulsing red) or a grey NO READING (checked by injecting fake
stats), VT323 (header, big values,
status word) and Share Tech Mono (small text, axis labels) are loaded and used (W4e),
there are exactly TWO graphs (IR about 65 % of the height, Motion about 35 %; no Red graph),
the IR graph has no horizontal (zero) line, the text is big (minimum font sizes, W4d),
frames and scrolling are smooth, the page fits ONE screen (no scrolling) at 1366x768, 1920x1080
and the smaller real-Chrome-window viewports 1366x625 and 1280x560.
(The Red channel is still processed by the backend for SpO2; test_dsp.py / test_server.py cover that.)
Screenshots are saved to PPG\\web\\shots\\.

    PPG\\.venv\\Scripts\\python.exe PPG\\web\\test_browser.py [replay_csv] [seconds_per_size]
"""
import asyncio
import base64
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request

import websockets

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SHOTS = os.path.join(HERE, "shots")
PORT, DEBUG = 8766, 9333
CSV = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "logs", "ppg_log_20261122_190524.csv")
SECONDS = float(sys.argv[2]) if len(sys.argv) > 2 else 18.0
BROWSERS = [r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe"]

PROBE = """(() => {
  const t = (id) => document.getElementById(id).textContent;
  const r = (el) => { const b = el.getBoundingClientRect(); return [Math.round(b.left), Math.round(b.top), Math.round(b.right), Math.round(b.bottom)]; };
  const px = (sel) => parseFloat(getComputedStyle(document.querySelector(sel)).fontSize);
  const ff = (sel) => getComputedStyle(document.querySelector(sel)).fontFamily;
  const st = window.__ppgStats;
  const fr = st.frames / ((performance.now() - st.t0) / 1000);
  const txt = document.body.innerText;
  return JSON.stringify({ bpm: t('bpm'), spo2: t('spo2'), status: t('status'), statusSub: t('statusSub'),
    source: t('source'), banner: document.getElementById('banner').className,
    side: r(document.querySelector('.side')), main: r(document.querySelector('.main')),
    cardLabels: [...document.querySelectorAll('.card .label')].map((e) => e.textContent.trim()),
    cardRects: [...document.querySelectorAll('.card')].map((c) => r(c)),
    tier: t('tier'), tierData: document.getElementById('tierCard').dataset.tier, tierSub: t('tierSub'),
    tierInSidebar: document.querySelector('.side').contains(document.getElementById('tierCard')),
    hasBattery: !!document.getElementById('batt') || /battery/i.test(txt),
    hasFinger: /finger/i.test(txt),
    hasHelp: !!document.getElementById('help') || !!document.getElementById('helpBtn') || !!document.getElementById('helpClose') ||
             /rejection/i.test(txt) || document.querySelectorAll('button').length > 0,
    hasRate: !!document.getElementById('rate') || !!document.getElementById('rateSub') || /sampling|samples\\/s/i.test(txt),
    oldWords: (txt.match(/\\b(good|settling|poor signal)\\b/gi) || []),
    fontFamily: getComputedStyle(document.body).fontFamily, titleFont: getComputedStyle(document.getElementById('status')).fontFamily,
    ff: { brand: ff('.brand-name'), bpm: ff('.c-hr .value'), spo2: ff('.c-spo2 .value'), status: ff('.c-status .value.status'),
          label: ff('.card .label'), sub: ff('.card .sub'), unit: ff('.card .unit'), chip: ff('.chip'), title: ff('.chart-title'),
          small: ff('.chart-title small'), tick: window.__ppgCharts.ir.ctx.font },
    bodyBg: getComputedStyle(document.body).backgroundColor,
    cols: [window.__ppgCol.ir, window.__ppgCol.mov],
    fps: Math.round(fr), maxDtMs: Math.round(st.maxDtMs), slow: st.slow, jumps: st.jumps,
    docH: document.documentElement.scrollHeight, winH: innerHeight, docW: document.documentElement.scrollWidth, winW: innerWidth,
    charts: ['cIr', 'cMov'].map((i) => r(document.getElementById(i))),
    nCanvas: document.querySelectorAll('canvas').length, nSections: document.querySelectorAll('section.chart').length,
    hasRedChart: !!document.getElementById('cRed') || /red pulse/i.test(txt) || !!window.__ppgCharts.red,
    chartKeys: Object.keys(window.__ppgCharts),
    fs: { bpm: px('.c-hr .value'), spo2: px('.c-spo2 .value'), status: px('.c-status .value.status'), label: px('.card .label'),
          sub: px('.card .sub'), unit: px('.card .unit'), brand: px('.brand-name'), brandSub: px('.brand-sub'), chip: px('.chip'),
          title: px('.chart-title'), small: px('.chart-title small'), tick: window.__ppgCharts.ir.fz },
    cards: [...document.querySelectorAll('.card')].map((c) => [c.scrollWidth > c.clientWidth + 1, c.scrollHeight > c.clientHeight + 1]),
    beats: window.__ppg.beats.size, lastIdx: window.__ppg.lastIdx, disp: Math.round(window.__ppg.disp) });
})()"""

SMOOTH_JS = """new Promise((res) => { const xs = []; let n = 0;
  function f() { xs.push([performance.now(), window.__ppg.disp]); if (++n < 180) requestAnimationFrame(f); else res(JSON.stringify(xs)); }
  requestAnimationFrame(f); })"""

UI_JS = """(() => {
  document.getElementById('axes').click(); const ax = window.__ppg.showAxes; document.getElementById('axes').click();
  return JSON.stringify({ ax }); })()"""

# Pixel check of the two charts (device pixel ratio is 1 in this test): is there a horizontal line
# (a row where more than 60 % of the plot width has the grid or the axis colour)? The IR
# chart must have NONE (no zero line, no horizontal grid); the Motion chart keeps its grid.
LINES_JS = """(() => {
  const near = (d, i, c) => Math.abs(d[i] - c[0]) < 6 && Math.abs(d[i + 1] - c[1]) < 6 && Math.abs(d[i + 2] - c[2]) < 6;
  const res = {};
  for (const [name, id] of [['ir', 'cIr'], ['mov', 'cMov']]) {
    const ch = window.__ppgCharts[name], cv = document.getElementById(id), c = cv.getContext('2d');
    const x0 = Math.round(ch.x0) + 2, w = Math.round(ch.pw) - 4, y0 = Math.round(ch.y0) + 3, y1 = Math.round(ch.y1) - 2;
    const img = c.getImageData(x0, y0, w, y1 - y0).data;
    let rows = 0;
    for (let y = 0; y < y1 - y0; y++) {
      let n = 0;
      for (let x = 0; x < w; x++) { const i = (y * w + x) * 4; if (near(img, i, [27, 37, 45]) || near(img, i, [74, 89, 102])) n++; }
      if (n > 0.6 * w) rows++;
    }
    res[name] = { rows, pulse: ch.pulse, w, h: y1 - y0 };
  }
  return JSON.stringify(res); })()"""

# W7: inject fake stats (what server.py would send) into the page and read the 03 RESULTS STATUS card back:
# text, colours, data-tier, animation, SpO2 value, the layout (no overflow, no scrollbar) and, for CRITICAL,
# that the card really pulses (its background colour changes over time). S.freeze keeps live data from overwriting it.
TIER_JS = """(async () => {
  const S = window.__ppg, $ = (id) => document.getElementById(id), cs = (el) => getComputedStyle(el);
  const base = { status: 'STABLE', bpm: 72, bpm_grey: false, spo2: 99, spo2_grey: false, spo2_tier: null, mode: 'replay',
                 link: 'replay', link_text: 'replay', perfusion_pct: 0.2, fs: 104 };
  const cases = [['NORMAL', { spo2: 99, spo2_tier: 'NORMAL' }], ['INSUFFICIENT', { spo2: 96, spo2_tier: 'INSUFFICIENT' }],
    ['DECREASED', { spo2: 93, spo2_tier: 'DECREASED' }], ['LOW', { spo2: 90, spo2_tier: 'LOW' }],
    ['CRITICAL', { spo2: 85, spo2_tier: 'CRITICAL' }],
    ['NO CONTACT', { status: 'NO CONTACT', bpm: null, spo2: null }], ['MOTION', { status: 'MOTION ARTIFACT', spo2: 85, spo2_grey: true }],
    ['ACQUIRING', { status: 'ACQUIRING', bpm: null, spo2: null }], ['DISCONNECTED', { status: 'DISCONNECTED', bpm: null, spo2: null }]];
  const wait = (ms) => new Promise((r) => setTimeout(r, ms));
  S.freeze = true;
  const out = [];
  for (const [name, patch] of cases) {
    window.__ppgUpdateCards(Object.assign({}, base, patch));
    await wait(120);
    const card = $('tierCard'), t = $('tier');
    const o = { name, text: t.textContent, color: cs(t).color, dot: cs($('tierDot')).backgroundColor, border: cs(card).borderLeftColor,
      data: card.dataset.tier, anim: cs(card).animationName, sub: $('tierSub').textContent, spo2: $('spo2').textContent,
      status: $('status').textContent, ovf: [...document.querySelectorAll('.card')].map((c) => c.scrollWidth > c.clientWidth + 1 || c.scrollHeight > c.clientHeight + 1),
      docH: document.documentElement.scrollHeight, winH: innerHeight, bottom: Math.round(document.querySelector('.cards').getBoundingClientRect().bottom),
      subClip: $('tierSub').scrollHeight > $('tierSub').clientHeight + 1 };
    if (name === 'CRITICAL' || name === 'LOW' || name === 'NORMAL') {                       // does the card pulse?
      const bg = new Set(); const t0 = performance.now();
      while (performance.now() - t0 < 1900) { bg.add(cs(card).backgroundColor); await wait(60); }
      o.bgColours = bg.size;
    }
    out.push(o);
  }
  S.freeze = false;
  return JSON.stringify(out);
})()"""

FONT_JS = """Promise.all([document.fonts.load('48px "VT323"', '74 99 STABLE'), document.fonts.load('16px "Share Tech Mono"', 'COB80 5S')]).then((l) => JSON.stringify({
  vt: l[0].length, st: l[1].length, okVt: document.fonts.check('48px "VT323"'), okSt: document.fonts.check('16px "Share Tech Mono"'),
  loaded: [...document.fonts].filter((f) => f.status === 'loaded').map((f) => f.family.replace(/"/g, '')) }))"""


class Cdp:
    """Minimal Chrome DevTools Protocol client."""

    def __init__(self, ws):
        self.ws, self.n, self.waiting, self.errors, self.logs = ws, 0, {}, [], []

    async def pump(self):
        async for raw in self.ws:
            m = json.loads(raw)
            p = m.get("params", {})
            if "id" in m and m["id"] in self.waiting:
                self.waiting.pop(m["id"]).set_result(m)
            elif m.get("method") == "Runtime.exceptionThrown":
                d = p["exceptionDetails"]
                self.errors.append("EXCEPTION " + str(d.get("exception", {}).get("description", d.get("text", "")))[:300])
            elif m.get("method") == "Runtime.consoleAPICalled" and p["type"] in ("error", "assert"):
                self.errors.append("console." + p["type"] + " " + str([a.get("value", a.get("description")) for a in p["args"]])[:300])
            elif m.get("method") == "Log.entryAdded" and p["entry"]["level"] == "error":
                self.logs.append(p["entry"].get("text", "") + " " + p["entry"].get("url", ""))

    async def call(self, method, **params):
        self.n += 1
        fut = asyncio.get_event_loop().create_future()
        self.waiting[self.n] = fut
        await self.ws.send(json.dumps({"id": self.n, "method": method, "params": params}))
        return (await asyncio.wait_for(fut, 30)).get("result", {})

    async def eval(self, js, **kw):
        r = await self.call("Runtime.evaluate", expression=js, returnByValue=True, **kw)
        return r["result"].get("value")

    async def shot(self, path):
        s = await self.call("Page.captureScreenshot", format="png")
        with open(path, "wb") as f:
            f.write(base64.b64decode(s["data"]))


async def run_browser(rows):
    def check(name, ok, info=""):
        rows.append((name, bool(ok), info))

    targets = []
    for _ in range(60):
        try:
            targets = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{DEBUG}/json", timeout=1).read())
            if any(t["type"] == "page" for t in targets):
                break
        except Exception:
            pass
        await asyncio.sleep(0.25)
    page = next(t for t in targets if t["type"] == "page")
    async with websockets.connect(page["webSocketDebuggerUrl"], max_size=None) as ws:
        cdp = Cdp(ws)
        pump = asyncio.create_task(cdp.pump())
        for d in ("Runtime", "Page", "Log"):
            await cdp.call(d + ".enable")
        os.makedirs(SHOTS, exist_ok=True)
        # W4: the first two are monitor sizes; the last two are what a real Chrome window on a
        # 1366x768 laptop / a 1280x720 screen at 150 % scaling leaves for the page (browser tabs +
        # address bar + Windows taskbar already subtracted). The page must fit ALL of them.
        # `full` = also run the data / animation checks (slow); the small sizes only check layout.
        for (w, h, full) in ((1366, 768, True), (1920, 1080, True), (1366, 625, False), (1280, 560, False)):
            tag = f"{w}x{h}"
            await cdp.call("Emulation.setDeviceMetricsOverride", width=w, height=h, deviceScaleFactor=1, mobile=False)
            await cdp.call("Page.navigate", url=f"http://127.0.0.1:{PORT}/")
            await asyncio.sleep(SECONDS if full else 6.0)
            p = json.loads(await cdp.eval(PROBE))
            await cdp.shot(os.path.join(SHOTS, f"live_{tag}.png"))
            if full:
                check(f"{tag}: cards filled in (BPM, status) with the formal status words",
                      p["bpm"] != "--" and p["status"] in ("STABLE", "ACQUIRING", "MOTION ARTIFACT", "WEAK SIGNAL"),
                      f"BPM {p['bpm']}, SpO2 {p['spo2']}, status {p['status']}, {p['statusSub']}")
                check(f"{tag}: no old status words (GOOD / SETTLING / POOR SIGNAL) on the page", not p["oldWords"],
                      f"found {p['oldWords']}")
            check(f"{tag}: no page scrolling needed", p["docH"] <= p["winH"] + 1 and p["docW"] <= p["winW"] + 1,
                  f"doc {p['docW']}x{p['docH']} in window {p['winW']}x{p['winH']}")
            check(f"{tag}: no card text overflow", not any(a or b for a, b in p["cards"]), str(p["cards"]))
            ch = p["charts"]
            sd, mn = p["side"], p["main"]
            check(f"{tag}: sidebar on the left, graphs on the right",
                  sd[2] <= mn[0] + 1 and sd[0] == 0 and sd[3] <= p["winH"] + 1 and all(c[0] >= sd[2] for c in ch),
                  f"sidebar {sd}, main panel {mn}")
            check(f"{tag}: exactly 4 cards in the order 01 HEART RATE, 02 SPO2 UNCALIBRATED, 03 RESULTS STATUS, 04 SIGNAL STATUS; no battery, no 'finger' text",
                  len(p["cardLabels"]) == 4 and not p["hasBattery"] and not p["hasFinger"]
                  and [l[:2] for l in p["cardLabels"]] == ["01", "02", "03", "04"]
                  and [l[2:].strip().lower() for l in p["cardLabels"]] == ["heart rate", "spo2 uncalibrated", "results status", "signal status"]
                  and p["tierInSidebar"],
                  f"{p['cardLabels']}, battery text {p['hasBattery']}, finger text {p['hasFinger']}")
            cr = p["cardRects"]
            check(f"{tag}: the 4 cards are stacked top to bottom without overlap and end inside the window (100vh, no scrollbar)",
                  len(cr) == 4 and all(cr[i][3] <= cr[i + 1][1] + 1 for i in range(3)) and cr[3][3] <= p["winH"] + 1
                  and all(c[3] - c[1] >= 60 for c in cr),
                  f"card tops/bottoms {[(c[1], c[3]) for c in cr]}, card heights {[c[3] - c[1] for c in cr]}, window {p['winH']}")
            # W7: drive card 03 with injected stats: all five tiers + the 'no reading' cases (see TIER_JS)
            tj = json.loads(await cdp.eval(TIER_JS, awaitPromise=True))
            by = {x["name"]: x for x in tj}
            want = {"NORMAL": ("NORMAL", "rgb(61, 220, 132)", "normal", "Normal oxygen levels; no action needed"),
                    "INSUFFICIENT": ("INSUFFICIENT", "rgb(255, 225, 77)", "insufficient", "Low risk; tolerable, monitor / consult doctor"),
                    "DECREASED": ("DECREASED", "rgb(255, 122, 26)", "decreased", "Medium risk; intervention needed"),
                    "LOW": ("LOW (HYPOXIA)", "rgb(255, 82, 82)", "low", "High risk; immediate medical attention"),
                    "CRITICAL": ("CRITICAL", "rgb(255, 82, 82)", "critical", "Severe hypoxia; immediate medical attention")}
            bad = [(k, by[k]["text"], by[k]["color"], by[k]["data"], by[k]["sub"]) for k, (tx, col, dt, note) in want.items()
                   if not (by[k]["text"] == tx and by[k]["color"] == col and by[k]["dot"] == col and by[k]["data"] == dt and by[k]["sub"] == note)]
            check(f"{tag}: 03 RESULTS STATUS shows the right word, colour (green / yellow / orange / red / red) and risk note for all 5 tiers",
                  not bad, f"mismatches: {bad}; seen {[(x['name'], x['text'], x['color']) for x in tj[:5]]}")
            check(f"{tag}: red pulse only for LOW and CRITICAL (below 92 %): animation set, colour really changes; NORMAL stays calm",
                  by["LOW"]["anim"] == "tierPulseLow" and by["CRITICAL"]["anim"] == "tierPulseCritical"
                  and by["NORMAL"]["anim"] == "none" and by["INSUFFICIENT"]["anim"] == "none" and by["DECREASED"]["anim"] == "none"
                  and by["LOW"]["bgColours"] >= 4 and by["CRITICAL"]["bgColours"] >= 4 and by["NORMAL"]["bgColours"] == 1,
                  f"animations {[(k, by[k]['anim']) for k in want]}; distinct background colours in 1.9 s: LOW {by['LOW']['bgColours']}, "
                  f"CRITICAL {by['CRITICAL']['bgColours']}, NORMAL {by['NORMAL']['bgColours']}")
            nr = [by[k] for k in ("NO CONTACT", "MOTION", "ACQUIRING", "DISCONNECTED")]
            check(f"{tag}: no valid SpO2 (NO CONTACT / MOTION ARTIFACT / ACQUIRING / DISCONNECTED) -> grey '-- NO READING', no pulse, never a false alert",
                  all(x["text"] == "-- NO READING" and x["color"] == "rgb(123, 135, 148)" and x["data"] == "none" and x["anim"] == "none"
                      for x in nr), str([(x["name"], x["text"], x["color"], x["anim"]) for x in nr]))
            check(f"{tag}: card 04 SIGNAL STATUS still shows the signal word (STABLE / NO CONTACT / MOTION ARTIFACT / ACQUIRING / DISCONNECTED)",
                  [by[k]["status"] for k in ("NORMAL", "NO CONTACT", "MOTION", "ACQUIRING", "DISCONNECTED")]
                  == ["STABLE", "NO CONTACT", "MOTION ARTIFACT", "ACQUIRING", "DISCONNECTED"],
                  str([(x["name"], x["status"]) for x in tj]))
            check(f"{tag}: with every tier shown the page still fits one screen: no card overflow, no clipped note, no scrollbar",
                  all(not any(x["ovf"]) and not x["subClip"] and x["docH"] <= x["winH"] + 1 and x["bottom"] <= x["winH"] + 1 for x in tj),
                  str([(x["name"], x["ovf"], x["subClip"], x["docH"], x["winH"]) for x in tj if any(x["ovf"]) or x["subClip"] or x["docH"] > x["winH"] + 1]))
            await cdp.eval("window.__ppg.freeze = true; window.__ppgUpdateCards(Object.assign({status:'STABLE',bpm:72,bpm_grey:false,spo2:85,spo2_grey:false,"
                           "spo2_tier:'CRITICAL',mode:'replay',link:'replay',link_text:'replay',perfusion_pct:0.2,fs:104}, {})); 0")
            await asyncio.sleep(0.45)
            await cdp.shot(os.path.join(SHOTS, f"tier_critical_{tag}.png"))
            await cdp.eval("window.__ppg.freeze = false; 0")
            check(f"{tag}: no sampling-rate card, no help button / dialog / any button",
                  not p["hasRate"] and not p["hasHelp"],
                  f"sampling-rate element or text: {p['hasRate']}, help/rejection/button element or text: {p['hasHelp']}")
            check(f"{tag}: exactly two graphs (IR on top, Motion below), no Red graph",
                  len(ch) == 2 and p["nCanvas"] == 2 and p["nSections"] == 2 and not p["hasRedChart"]
                  and p["chartKeys"] == ["ir", "mov"],
                  f"canvases {p['nCanvas']}, chart sections {p['nSections']}, red chart present {p['hasRedChart']}, charts {p['chartKeys']}")
            check(f"{tag}: two charts stacked inside the window",
                  all(c[2] > c[0] + 300 and c[3] > c[1] + 60 for c in ch)
                  and ch[0][3] <= ch[1][1] + 30 and ch[1][3] <= p["winH"] + 1, str(ch))
            h_ir, h_mov = ch[0][3] - ch[0][1], ch[1][3] - ch[1][1]
            share = h_ir / max(1, h_ir + h_mov)
            check(f"{tag}: IR about 65 % / Motion about 35 % of the graph height",
                  0.58 <= share <= 0.72, f"IR canvas {h_ir} px, Motion canvas {h_mov} px, IR share {100 * share:.0f} %")
            check(f"{tag}: Movement chart fully visible and readable",
                  ch[1][3] <= p["winH"] and h_mov >= 50,
                  f"movement canvas {h_mov} px high, bottom edge {ch[1][3]} of {p['winH']}")
            # W4d: big text. Minimums are for the 1366x768 / 1920x1080 monitors; the two small
            # real-window viewports only need the clamp() lower bounds.
            f_ = p["fs"]
            if h >= 700:
                lim = {"bpm": 50, "spo2": 50, "status": 22, "label": 16, "sub": 15, "brand": 26, "title": 18, "small": 14, "tick": 14}
            else:
                lim = {"bpm": 36, "spo2": 36, "status": 18, "label": 12, "sub": 12, "brand": 22, "title": 14, "small": 12, "tick": 13}
            small = {k: f_[k] for k, v in lim.items() if f_[k] < v}
            check(f"{tag}: text is big (metric values, card titles, header, graph titles / labels)", not small,
                  f"font px {f_}; too small vs minimum {lim}: {small}")
            if full:
                check(f"{tag}: animation frame rate and clock", p["fps"] >= 30 and p["jumps"] == 0,
                      f"{p['fps']} fps, worst gap {p['maxDtMs']} ms, frames >50 ms: {p['slow']}, clock jumps {p['jumps']}")
                check(f"{tag}: beats are marked", p["beats"] >= 5,
                      f"{p['beats']} beats in memory, display position {p['disp']} / newest sample {p['lastIdx']}")
                check(f"{tag}: error banner hidden while data flows", "hidden" in p["banner"], p["banner"])
                check(f"{tag}: dark theme, IR cyan, Motion amber",
                      p["bodyBg"] in ("rgb(8, 11, 14)",) and p["cols"] == ["#22d3ee", "#ffc233"],
                      f"background {p['bodyBg']}, trace colours IR/Motion {p['cols']}")
                f = json.loads(await cdp.eval(FONT_JS, awaitPromise=True))
                g = p["ff"]
                big = all(g[k].startswith('VT323') and "monospace" in g[k] for k in ("brand", "bpm", "spo2", "status"))
                small = all(g[k].startswith('"Share Tech Mono"') and "monospace" in g[k]
                            for k in ("label", "sub", "unit", "chip", "title", "small"))
                check(f"{tag}: VT323 (header + big values + STABLE) and Share Tech Mono (small text) are loaded and used, monospace fallback",
                      f["okVt"] and f["okSt"] and f["vt"] >= 1 and f["st"] >= 1 and "VT323" in f["loaded"]
                      and "Share Tech Mono" in f["loaded"] and big and small and "Pixelify" not in json.dumps(g),
                      f"loaded {f['loaded']}; header/values/status {[g[k][:12] for k in ('brand', 'bpm', 'spo2', 'status')]}; "
                      f"small text {[g[k][:18] for k in ('label', 'sub', 'unit', 'chip', 'title', 'small')]}")
                check(f"{tag}: graph axis labels use Share Tech Mono (canvas font)",
                      "Share Tech Mono" in g["tick"], f"canvas font {g['tick']}")
                ln = json.loads(await cdp.eval(LINES_JS))
                check(f"{tag}: IR graph has no horizontal line (no zero line, no grid); Motion keeps its grid",
                      ln["ir"]["rows"] == 0 and ln["ir"]["pulse"] and ln["mov"]["rows"] >= 1,
                      f"horizontal line rows (>60 % of the plot width): IR {ln['ir']['rows']}, Motion {ln['mov']['rows']}")
        xs = json.loads(await cdp.eval(SMOOTH_JS, awaitPromise=True))
        # Per-frame steps are not reliable here: this probe's callback may run before or after the
        # app's callback inside the same frame (steps alternate 0 / 2x). Use 15-frame windows.
        W = 15
        steps = [(xs[i + W][1] - xs[i][1]) / max(1e-6, (xs[i + W][0] - xs[i][0]) / 1000) for i in range(len(xs) - W)]
        back = sum(1 for a, b in zip(xs, xs[1:]) if b[1] < a[1] - 1e-9)
        med = sorted(steps)[len(steps) // 2]
        dev = max(abs(s - med) / max(med, 1e-6) for s in steps)
        check("scroll speed steady (15-frame windows), never backwards", back == 0 and dev < 0.35 and 85 <= med <= 125,
              f"median {med:.1f} samples/s (expected about 104), min {min(steps):.0f}, max {max(steps):.0f}, "
              f"worst deviation {100 * dev:.0f} %, backwards steps {back}")
        v = json.loads(await cdp.eval(UI_JS))
        check("axes checkbox toggles (the help dialog no longer exists)", v["ax"], str(v))
        check("no console errors / exceptions", not cdp.errors and not cdp.logs, "; ".join(cdp.errors + cdp.logs)[:600])
        # Close the page first so its WebSocket ends cleanly. Killing the browser with the socket
        # still open can make Windows' asyncio print a harmless "connection reset" traceback in the
        # server console, which would make the "server console has no errors" check flaky.
        await cdp.call("Page.navigate", url="about:blank")
        await asyncio.sleep(1.5)
        pump.cancel()


def main():
    browser = next((b for b in BROWSERS if os.path.isfile(b)), None)
    if not browser:
        print("No Edge/Chrome found")
        return 1
    srv = subprocess.Popen([sys.executable, "-u", os.path.join(HERE, "server.py"), "--replay", CSV, "--loop",
                            "--port", str(PORT)], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    prof = tempfile.mkdtemp(prefix="ppgtest_")
    br = subprocess.Popen([browser, "--headless=new", f"--remote-debugging-port={DEBUG}", f"--user-data-dir={prof}",
                           "--no-first-run", "--disable-gpu", "--window-size=1920,1080", "about:blank"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    rows, console = [], ""
    try:
        time.sleep(2)
        asyncio.run(run_browser(rows))
    except Exception as e:
        rows.append(("test harness ran to the end", False, repr(e)))
    finally:
        br.terminate()
        srv.terminate()
        try:
            console = srv.communicate(timeout=5)[0]
        except Exception:
            srv.kill()
    bad_console = "Traceback" in console or "[processing error]" in console
    rows.append(("server console has no errors", not bad_console,
                 ("server console (last 1500 chars): " + console[-1500:].replace("\n", " | ")) if bad_console else ""))
    w = max(len(r[0]) for r in rows)
    for name, ok, info in rows:
        print(f"{'PASS' if ok else 'FAIL'}  {name:<{w}}  {info}")
    bad = sum(1 for r in rows if not r[1])
    print(f"\n{len(rows) - bad}/{len(rows)} passed")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())

