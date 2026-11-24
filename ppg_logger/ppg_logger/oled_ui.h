/*
  oled_ui.h - W5: status screen on the 128x64 OLED (yy_m242oled, SSD1309) of the forehead monitor.

  Shows, large and high-contrast:   BPM | SpO2 (uncalibrated)   and the SIGNAL STATUS in a bar at the bottom.
  No battery, no waveform. The numbers are NOT computed here: the PC (web\server.py, which runs the validated
  dsp.py) sends one short text line back over the BLE UART RX characteristic (6E400002-...), at most 2 per
  second, and the board only displays it:

        O,<bpm>,<spo2>,<status>,<flags>\n          e.g.  O,74,98,3,0\n      (at most 14 bytes: fits one BLE packet)
        bpm / spo2 : integer, -1 = no value          status : see OLED_ST_* below
        flags      : bit0 = BPM is "on hold" (last valid value, no longer updating), bit1 = same for SpO2

  Hardware : OLED on the XIAO hardware I2C (D4 = SDA, D5 = SCL), the SAME bus as the MAX30102 (0x57).
             The OLED answers at 0x3C (some modules 0x3D; both are tried at boot).
  Library  : "U8g2" by oliver (Library Manager). Written against U8g2 2.36.19.

  HOW THIS FILE KEEPS THE PPG SAMPLING (about 104 Hz) AND BLE HEALTHY (it shares the I2C bus):
    1. A frame is drawn into U8g2's RAM buffer (CPU only, no I2C, about 1-2 ms), at most every
       OLED_MIN_INTERVAL_MS (500 ms = 2 Hz) and ONLY when a shown value changed (plus a refresh every
       OLED_REFRESH_MS, which also repairs a glitched screen).
    2. The buffer is sent to the display ONE 128-byte PAGE per call of oledTick() (8 pages per frame, each
       a few ms at 400 kHz), i.e. one page per loop() pass. loop() drains the MAX30102 FIFO on every pass, so
       the sensor is never left alone for longer than one page while its FIFO holds 32 samples (about 300 ms).
       Sending a whole frame in one go would take roughly 30 ms at 400 kHz (about 120 ms at 100 kHz).
    3. U8g2 is told to use 400 kHz (the same clock as the MAX30102), so it never slows the bus down.
    4. The BLE RX bytes are polled in loop() (no callback), at most 64 bytes per pass.
    5. If the OLED does not answer at boot, nothing is drawn and it is looked for again every 3 s.

  W7 - SpO2 RESULTS STATUS in the bottom bar (visual only: NO buzzer / LED / motor, just this screen).
  The panel is MONOCHROME BLUE (1 bit per pixel) and is read by coworkers from a distance, so the five tiers
  differ by PATTERN and MOTION, never by colour. Whenever a VALID SpO2 reading is present (status STABLE, a value,
  not "on hold") the bottom bar shows the tier instead of the signal status:

      98-100 %   "O2: NORMAL"        thin 1 px outlined bar, steady (calm)
      95-97  %   "O2: INSUFFICIENT"  solid lit bar, dark text, steady
      92-94  %   "O2: DECREASED"     solid lit bar, dark text, steady, dashed dark edge (caution tape)
      88-91  %   "HYPOXIA! LOW O2"   bar BLINKS ~1 Hz: solid <-> thick 2 px outline
      < 88   %   "DANGER: CRITICAL"  solid bar AND the whole screen is INVERTED about 2.5 times a second
                                     (hardware command 0xA7 / 0xA6, a few bytes, no page transfer) so it is
                                     seen from meters away in a dark tunnel

  No valid reading (NO CONTACT, ACQUIRING, MOTION, WEAK SIGNAL, SATURATED, no sensor, no PC LINK, held value) ->
  the old status bar, so nobody ever sees a false alert. The tier comes from the "O,..." line (no protocol
  change); the rule is the same as spo2_tier() in web\server.py (test_oled.py cross-checks the thresholds).
  Animation cost on the bus: a blink toggle re-sends only pages 6-7 (the bar, 256 bytes), the inversion is one
  command; a data change still sends the 8 pages one per loop() pass as before.

  The agent could compile this with arduino-cli but could NOT see the real screen or measure the real I2C
  timing: the user must verify the layout and the samples/s / lost / bad numbers on the real board.
*/
#pragma once
#include <Arduino.h>
#include <Wire.h>
#include <U8g2lib.h>

// =====================  OLED CONFIG (change here)  =====================
const uint32_t OLED_BUS_HZ          = 400000;   // I2C clock U8g2 uses; keep equal to the MAX30102 clock
const uint8_t  OLED_CONTRAST        = 255;      // 0-255 (255 = brightest; lower it to reduce OLED ageing)
const uint32_t OLED_MIN_INTERVAL_MS = 500;      // redraw at most 2 times per second ...
const uint32_t OLED_REFRESH_MS      = 5000;     // ... and at least once every 5 s even if nothing changed
const uint32_t OLED_LINK_TIMEOUT_MS = 4000;     // no "O," line from the PC for this long -> "NO PC LINK"
const uint32_t OLED_RETRY_MS        = 3000;     // look for the OLED again this often while it is missing
// W7 SpO2 results status: tier lower limits in percent (same as SPO2_TIERS in web\server.py; test_oled.py checks it)
const int16_t  OLED_SPO2_NORMAL_MIN       = 98; // 98-100 NORMAL
const int16_t  OLED_SPO2_INSUFFICIENT_MIN = 95; // 95-97  INSUFFICIENT
const int16_t  OLED_SPO2_DECREASED_MIN    = 92; // 92-94  DECREASED
const int16_t  OLED_SPO2_LOW_MIN          = 88; // 88-91  LOW (HYPOXIA); below 88 = CRITICAL
const uint32_t OLED_BLINK_LOW_HALF_MS  = 500;   // LOW: bar changes every 500 ms = about 1 Hz blink
const uint32_t OLED_BLINK_CRIT_HALF_MS = 200;   // CRITICAL: screen inversion toggles every 200 ms = 2.5 Hz
// =======================================================================

// SSD1309 128x64, full frame buffer in RAM (1 KB, "_F_"), hardware I2C, no reset pin.
// FALLBACK: if the screen stays blank, shows garbage, or the picture is shifted / has a dark line, change
// NONAME0 to NONAME2 (U8G2_SSD1309_128X64_NONAME2_F_HW_I2C: a second init sequence for the same controller,
// U8g2 lists both for different module batches). Nothing else has to change.
U8G2_SSD1309_128X64_NONAME0_F_HW_I2C u8g2(U8G2_R0, U8X8_PIN_NONE);

// Status codes (0-6 come from the PC, 7 and 8 are produced by the board itself).
enum : uint8_t {
  OLED_ST_NO_DATA    = 0,   // PC connected but not receiving samples
  OLED_ST_NO_CONTACT = 1,
  OLED_ST_ACQUIRING  = 2,
  OLED_ST_STABLE     = 3,
  OLED_ST_MOTION     = 4,   // "MOTION ARTIFACT" on the website (shortened: it must fit 128 px)
  OLED_ST_WEAK       = 5,   // "WEAK SIGNAL"
  OLED_ST_SATURATED  = 6,
  OLED_ST_NO_SENSOR  = 7,   // MAX3010x not found (board)
  OLED_ST_NO_LINK    = 8,   // nothing received from the PC for OLED_LINK_TIMEOUT_MS (board)
  OLED_ST_COUNT      = 9
};
static const char* const OLED_STATUS_TEXT[OLED_ST_COUNT] = {
  "NO DATA", "NO CONTACT", "ACQUIRING", "STABLE", "MOTION", "WEAK SIGNAL", "SATURATED", "NO SENSOR", "NO PC LINK"
};

struct OledInfo {
  int16_t bpm;       // -1 = unknown
  int16_t spo2;      // -1 = unknown (UNCALIBRATED placeholder formula on the PC)
  uint8_t status;    // OLED_ST_*
  uint8_t flags;     // bit0 BPM on hold, bit1 SpO2 on hold
};

static bool oledSame(const OledInfo& a, const OledInfo& b) {
  return a.bpm == b.bpm && a.spo2 == b.spo2 && a.status == b.status && a.flags == b.flags;
}

// ---- W7: SpO2 results status (tier) ----
enum : uint8_t {
  OLED_TIER_NONE         = 0,   // no valid SpO2 reading -> the bottom bar shows the signal status instead
  OLED_TIER_NORMAL       = 1,
  OLED_TIER_INSUFFICIENT = 2,
  OLED_TIER_DECREASED    = 3,
  OLED_TIER_LOW          = 4,   // HYPOXIA, blinking bar
  OLED_TIER_CRITICAL     = 5    // inverted-screen alert
};
static const char* const OLED_TIER_TEXT[6] = {
  "", "O2: NORMAL", "O2: INSUFFICIENT", "O2: DECREASED", "HYPOXIA! LOW O2", "DANGER: CRITICAL"
};

// A tier exists ONLY for a valid reading: the PC says STABLE, there is a value and it is not "on hold" (flags bit1).
// Everything else (NO CONTACT, ACQUIRING, MOTION, NO PC LINK, ...) gives NONE, so there is never a false alert.
static uint8_t oledTierOf(const OledInfo& s) {
  if (s.status != OLED_ST_STABLE || (s.flags & 2) || s.spo2 < 0) return OLED_TIER_NONE;
  if (s.spo2 >= OLED_SPO2_NORMAL_MIN)       return OLED_TIER_NORMAL;
  if (s.spo2 >= OLED_SPO2_INSUFFICIENT_MIN) return OLED_TIER_INSUFFICIENT;
  if (s.spo2 >= OLED_SPO2_DECREASED_MIN)    return OLED_TIER_DECREASED;
  if (s.spo2 >= OLED_SPO2_LOW_MIN)          return OLED_TIER_LOW;
  return OLED_TIER_CRITICAL;
}

// Blink phase of the bottom bar (0 / 1). Only the LOW tier animates the bar; every other tier is steady.
static uint8_t oledBarPhase(uint8_t tier, uint32_t nowMs) {
  return (tier == OLED_TIER_LOW) ? (uint8_t)((nowMs / OLED_BLINK_LOW_HALF_MS) & 1) : 0;
}

// ---- state ----
static const uint8_t OLED_PAGES = 8;            // 64 pixel rows / 8
static bool      oledOK = false;
static uint8_t   oledPage = OLED_PAGES;         // next page to send; OLED_PAGES = idle (nothing being sent)
static OledInfo  oledShown = { -2, -2, 255, 0 };            // impossible values -> the first frame is always drawn
static uint8_t   oledShownPhase = 0;            // bar blink phase of the frame in the RAM buffer
static bool      oledInverted = false;          // panel is in hardware "inverse display" mode (CRITICAL alert)
static OledInfo  oledRx = { -1, -1, OLED_ST_NO_LINK, 0 };   // last valid line from the PC
static bool      oledHaveRx = false;
static uint32_t  oledLastRxMs = 0;
static uint32_t  oledLastRenderMs = 0;
static uint32_t  oledLastProbeMs = 0;
static char      oledRxBuf[32];
static uint8_t   oledRxLen = 0;
static bool      oledRxSkip = false;            // discard the rest of an over-long line

// ---- diagnostics (the sketch prints them on USB Serial every few seconds) ----
static uint32_t  oledFrames = 0;                // frames rendered
static uint32_t  oledRxLines = 0;               // valid "O," lines received
static uint32_t  oledRxBad = 0;                 // rejected lines
static uint32_t  oledMaxPageUs = 0;             // longest single page transfer since the last diag print

// ---------------------------------------------------------------------------------
static bool oledAck(uint8_t addr7) {
  Wire.beginTransmission(addr7);
  return Wire.endTransmission() == 0;           // 0 = a device acknowledged this address
}

// Call once from setup(), AFTER the MAX30102 / IMU were started, then call Wire.setClock() there once more.
// Also called again by oledTick() every OLED_RETRY_MS while the display is missing.
static void oledBegin() {
  oledLastProbeMs = millis();
  uint8_t addr7 = 0;
  if (oledAck(0x3C)) addr7 = 0x3C;              // usual address (8-bit form 0x78)
  else if (oledAck(0x3D)) addr7 = 0x3D;         // some modules have the address jumper set the other way
  oledOK = (addr7 != 0);
  if (!oledOK) return;
  u8g2.setI2CAddress(addr7 << 1);               // U8g2 wants the 8-bit form
  u8g2.setBusClock(OLED_BUS_HZ);
  u8g2.begin();                                 // sends the init sequence and clears the screen (one-off, about 30 ms)
  u8g2.setContrast(OLED_CONTRAST);
  oledPage = OLED_PAGES;
  oledShown = { -2, -2, 255, 0 };
  oledShownPhase = 0;
  oledInverted = false;                         // the init sequence leaves the panel in normal (not inverse) mode
}

// ---------------------------------------------------------------------------------
// Parsing of "O,<bpm>,<spo2>,<status>,<flags>"
static bool oledParseInts(const char* p, long* out, int n) {
  for (int i = 0; i < n; i++) {
    char* end = nullptr;
    long v = strtol(p, &end, 10);
    if (end == p) return false;                 // no digits
    out[i] = v;
    if (i < n - 1) {
      if (*end != ',') return false;
      p = end + 1;
    } else if (*end != '\0') {
      return false;                             // trailing junk
    }
  }
  return true;
}

static void oledHandleLine(const char* line, uint32_t nowMs) {
  long v[4];
  bool ok = (line[0] == 'O' && line[1] == ',' && oledParseInts(line + 2, v, 4));
  if (ok) {
    ok = v[0] >= -1 && v[0] <= 300 && v[1] >= -1 && v[1] <= 100 &&
         v[2] >= 0 && v[2] <= OLED_ST_SATURATED && v[3] >= 0 && v[3] <= 3;
  }
  if (!ok) { oledRxBad++; return; }
  oledRx.bpm = (int16_t)v[0];
  oledRx.spo2 = (int16_t)v[1];
  oledRx.status = (uint8_t)v[2];
  oledRx.flags = (uint8_t)v[3];
  oledHaveRx = true;
  oledLastRxMs = nowMs;
  oledRxLines++;
}

// Read what the PC wrote to the BLE UART RX characteristic (bleuart is a Stream). At most 64 bytes per
// call so loop() is never held up; nothing else is expected on this channel.
static void oledPollRx(Stream& s, uint32_t nowMs) {
  for (int guard = 0; guard < 64 && s.available(); guard++) {
    int c = s.read();
    if (c < 0) break;
    if (c == '\n') {
      if (!oledRxSkip) { oledRxBuf[oledRxLen] = '\0'; oledHandleLine(oledRxBuf, nowMs); }
      oledRxLen = 0;
      oledRxSkip = false;
    } else if (c != '\r') {
      if (oledRxLen < sizeof(oledRxBuf) - 1) {
        oledRxBuf[oledRxLen++] = (char)c;
      } else {                                  // over-long line: drop it up to the next '\n'
        if (!oledRxSkip) oledRxBad++;
        oledRxSkip = true;
        oledRxLen = 0;
      }
    }
  }
}


// ---------------------------------------------------------------------------------
// Drawing (RAM only, no I2C traffic).
static const int OLED_W = 128;
static const int OLED_LABEL_BASE = 11;          // baseline of the small labels (top row)
static const int OLED_VAL_TOP = 14;             // the big numbers are centred between y = 14 ...
static const int OLED_VAL_H = 32;               // ... and y = 46
static const int OLED_BAR_Y = 48;               // status bar: y = 48 .. 63
static const int OLED_BAR_H = 16;

static void oledCentred(int x0, int w, int baseline, const char* s) {
  int tw = u8g2.getStrWidth(s);
  u8g2.drawStr(x0 + (w - tw) / 2, baseline, s);
}

// A big number centred in the column [x0, x0 + w). The largest font that fits is used. v < 0 draws two bars ("--").
static void oledDrawValue(int v, int x0, int w) {
  if (v < 0) {
    const int bw = 14, bh = 4, gap = 6;
    int bx = x0 + (w - (2 * bw + gap)) / 2;
    int by = OLED_VAL_TOP + (OLED_VAL_H - bh) / 2;
    u8g2.drawBox(bx, by, bw, bh);
    u8g2.drawBox(bx + bw + gap, by, bw, bh);
    return;
  }
  char buf[8];
  snprintf(buf, sizeof(buf), "%d", v);
  static const uint8_t* const fonts[3] = { u8g2_font_logisoso28_tn, u8g2_font_logisoso24_tn, u8g2_font_logisoso20_tn };
  for (int i = 0; i < 3; i++) {
    u8g2.setFont(fonts[i]);
    if (u8g2.getStrWidth(buf) <= w - 2) break;  // fits; otherwise try the next smaller font
  }
  int asc = u8g2.getAscent();
  oledCentred(x0, w, OLED_VAL_TOP + (OLED_VAL_H + asc) / 2, buf);
}

// W7: the bottom bar for a SpO2 tier. 1-bit patterns (the panel is monochrome blue): see the header comment.
// The longest texts ("O2: INSUFFICIENT", "DANGER: CRITICAL" = 16 characters) do not fit 128 px in the 9 px wide
// font, so the 7 px wide bold font is used when needed (16 x 7 = 112 px).
static void oledDrawTierBar(uint8_t tier, uint8_t phase) {
  const char* t = OLED_TIER_TEXT[tier];
  u8g2.setFont(u8g2_font_9x15B_tr);
  if (u8g2.getStrWidth(t) > OLED_W - 4) u8g2.setFont(u8g2_font_7x13B_tr);
  int base = OLED_BAR_Y + (OLED_BAR_H + u8g2.getAscent()) / 2;
  int tx = (OLED_W - u8g2.getStrWidth(t)) / 2;

  bool solid = (tier == OLED_TIER_INSUFFICIENT || tier == OLED_TIER_DECREASED || tier == OLED_TIER_CRITICAL ||
                (tier == OLED_TIER_LOW && phase == 0));
  if (solid) {
    u8g2.drawBox(0, OLED_BAR_Y, OLED_W, OLED_BAR_H);
    u8g2.setDrawColor(0);                       // dark text on the lit bar
    u8g2.drawStr(tx, base, t);
    if (tier == OLED_TIER_DECREASED) {          // "caution tape": dashed dark line inside the top and bottom edge
      for (int x = 2; x < OLED_W - 2; x += 6) {
        u8g2.drawHLine(x, OLED_BAR_Y + 1, 3);
        u8g2.drawHLine(x, OLED_BAR_Y + OLED_BAR_H - 2, 3);
      }
    }
    u8g2.setDrawColor(1);
  } else {                                      // NORMAL: thin 1 px outline; LOW (blink off phase): thick 2 px outline
    u8g2.drawFrame(0, OLED_BAR_Y, OLED_W, OLED_BAR_H);
    if (tier == OLED_TIER_LOW) u8g2.drawFrame(1, OLED_BAR_Y + 1, OLED_W - 2, OLED_BAR_H - 2);
    u8g2.drawStr(tx, base, t);
  }
}

// phase = blink phase of the bottom bar (see oledBarPhase); only used by the LOW tier.
static void oledRender(const OledInfo& s, uint8_t phase) {
  u8g2.clearBuffer();
  u8g2.setDrawColor(1);
  u8g2.setFontMode(1);                          // transparent glyph background

  // --- column labels ("*" = SpO2 is UNCALIBRATED) ---
  u8g2.setFont(u8g2_font_6x13B_tr);
  oledCentred(0, 64, OLED_LABEL_BASE, (s.flags & 1) ? "BPM HOLD" : "BPM");
  oledCentred(65, 63, OLED_LABEL_BASE, (s.flags & 2) ? "SpO2* HOLD" : "SpO2 %*");

  // --- divider between the two columns ---
  u8g2.drawVLine(64, 2, OLED_BAR_Y - 6);

  // --- the two big numbers ---
  oledDrawValue(s.bpm, 0, 64);
  oledDrawValue(s.spo2, 65, 63);

  // --- bottom bar ---
  uint8_t tier = oledTierOf(s);
  if (tier != OLED_TIER_NONE) {
    oledDrawTierBar(tier, phase);               // W7: valid SpO2 reading -> results status
    return;
  }
  // No valid SpO2 reading: the signal / connection status, exactly as before W7
  // (outlined for STABLE, filled with dark text for everything else).
  const char* t = OLED_STATUS_TEXT[s.status < OLED_ST_COUNT ? s.status : OLED_ST_NO_DATA];
  u8g2.setFont(u8g2_font_9x15B_tr);
  int base = OLED_BAR_Y + (OLED_BAR_H + u8g2.getAscent()) / 2;
  int tx = (OLED_W - u8g2.getStrWidth(t)) / 2;
  if (s.status == OLED_ST_STABLE) {
    u8g2.drawFrame(0, OLED_BAR_Y, OLED_W, OLED_BAR_H);
    u8g2.drawStr(tx, base, t);
  } else {
    u8g2.drawBox(0, OLED_BAR_Y, OLED_W, OLED_BAR_H);
    u8g2.setDrawColor(0);
    u8g2.drawStr(tx, base, t);
    u8g2.setDrawColor(1);
  }
}

// ---------------------------------------------------------------------------------
// Call once per loop() pass, AFTER the MAX30102 FIFO was drained. Does at most ONE of:
//   - send one 128-byte page of a frame that is already drawn, or
//   - draw a new frame into RAM (when something changed / the refresh is due), or
//   - look for a missing OLED (every OLED_RETRY_MS).
static void oledTick(uint32_t nowMs, bool sensorOk) {
  if (!oledOK) {
    if (nowMs - oledLastProbeMs >= OLED_RETRY_MS) {
      oledBegin();
      if (oledOK) Wire.setClock(OLED_BUS_HZ);   // keep the sensor bus at the same 400 kHz
    }
    return;
  }

  if (oledPage < OLED_PAGES) {                  // a frame is on its way: one page per pass
    uint32_t t0 = micros();
    u8g2.updateDisplayArea(0, oledPage, 16, 1); // tile units: x 0, page row, 16 tiles wide (= 128 px), 1 tile high
    uint32_t dt = micros() - t0;
    if (dt > oledMaxPageUs) oledMaxPageUs = dt;
    oledPage++;
    return;
  }

  // W7 CRITICAL alert: flip the whole panel between normal and inverse display with ONE tiny command
  // (SSD1309 0xA7 = inverse, 0xA6 = normal; 2 bytes on the bus, no pixel data, so it costs the PPG sampling
  // almost nothing). Based on what is on the screen now (oledShown), so the flashing stops with the next frame
  // once the reading is no longer CRITICAL (or the link / contact is lost).
  bool wantInv = (oledTierOf(oledShown) == OLED_TIER_CRITICAL) && (((nowMs / OLED_BLINK_CRIT_HALF_MS) & 1) != 0);
  if (wantInv != oledInverted) {
    uint32_t t0 = micros();
    u8g2.sendF("c", wantInv ? 0xA7 : 0xA6);
    uint32_t dt = micros() - t0;
    if (dt > oledMaxPageUs) oledMaxPageUs = dt;
    oledInverted = wantInv;
    return;                                     // at most one bus job per pass
  }

  // what should be on the screen now
  OledInfo want;
  if (!sensorOk)                                                         want = { -1, -1, OLED_ST_NO_SENSOR, 0 };
  else if (!oledHaveRx || nowMs - oledLastRxMs > OLED_LINK_TIMEOUT_MS)   want = { -1, -1, OLED_ST_NO_LINK, 0 };
  else                                                                   want = oledRx;

  uint32_t since = nowMs - oledLastRenderMs;
  bool changed = !oledSame(want, oledShown);
  if ((changed && since >= OLED_MIN_INTERVAL_MS) || since >= OLED_REFRESH_MS) {
    uint8_t phase = oledBarPhase(oledTierOf(want), nowMs);
    oledRender(want, phase);
    oledShown = want;
    oledShownPhase = phase;
    oledLastRenderMs = nowMs;
    oledPage = 0;                               // the next 8 passes send the pages
    oledFrames++;
    return;
  }

  // W7 LOW (HYPOXIA) blink: nothing but the bottom bar changes, so redraw into RAM and send only pages 6-7
  // (y = 48..63, 256 bytes) instead of the whole frame.
  uint8_t phase = oledBarPhase(oledTierOf(oledShown), nowMs);
  if (phase != oledShownPhase) {
    oledRender(oledShown, phase);
    oledShownPhase = phase;
    oledPage = OLED_BAR_Y / 8;                  // first page of the bar; the loop above sends it and page 7
    oledFrames++;
  }
}

