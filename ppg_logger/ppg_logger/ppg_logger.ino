/*
  PPG Logger - raw MAX3010x capture over BLE (Nordic UART) + USB Serial
  Board:    Seeed XIAO nRF52840 Sense (Plus)
  Core:     "Seeed nRF52 Boards" (the NON-mbed one, uses <bluefruit.h>)
            Tools > Board > Seeed nRF52 Boards > Seeed XIAO nRF52840 Sense
  Libraries (Library Manager):
            "SparkFun MAX3010x Pulse and Proximity Sensor Library"  (MAX30105.h)
            "Seeed Arduino LSM6DS3"   (optional IMU, same library as Erica's sketch)
            "U8g2" by oliver          (W5: OLED, see oled_ui.h in this folder)

  W5 OLED: the PC (web\server.py) sends "O,bpm,spo2,status,flags\n" back over the BLE UART RX characteristic
  about once per second; oled_ui.h shows it (BPM, SpO2 uncalibrated, status). The OLED is optional: if it is
  not found the sketch works exactly as before. The PPG / A / B lines below are unchanged.

  Output: one text line per item, about 100 PPG lines per second:

      count,t_us,ir,red\n           PPG sample
      A,count,ax_mg,ay_mg,az_mg\n   accelerometer, about every 100 ms (optional)
      B,count,batt_mV,charging\n    battery, once per second (charging: 1 yes, 0 no, -1 unknown)
                                    Battery code copied from Erica's battery_imu_ble.ino.
                                    NOT COMPILED by the agent: the user must verify.

  count : monotonic sample counter (uint32). The PC detects lost samples from gaps.
          (In "A" lines, count = number of PPG samples sent so far.)
  t_us  : micros() at the moment the sample was read out of the sensor FIFO.
          This is only an APPROXIMATION of the true sample time: samples drained
          together in one burst get nearly the same t_us. The sensor itself
          samples at exactly SAMPLE_RATE, so "count" is the reliable time base.
          micros() wraps every ~71.6 minutes.
  ir/red: raw 18-bit ADC values (0..262143).

  IMPORTANT: samples are read with check() + getFIFOIR()/getFIFORed()/nextSample().
  getIR()/getRed() are NOT used (they poll the sensor and can return stale values).
*/

#include <bluefruit.h>
#include <Wire.h>
#include "LSM6DS3.h"
#include "MAX30105.h"
#include "oled_ui.h"      // W5: 128x64 SSD1309 OLED (U8g2), shares the I2C bus D4/D5 with the MAX30102

// =====================  USER CONFIG (change here)  =====================
// FOREHEAD (reflectance) sensing: the sensor sits just above the right eyebrow. The pulse is only
// about 0.17 % of the DC level there (a finger gave about 1 %) and, with equal currents, the Red
// pulse came out about 5x weaker and much noisier than IR (Red DC about 33k vs IR about 58k counts
// in recent logs). So Red gets MORE current than IR. Each step is ~0.2 mA: 0x3F ~ 12.6 mA, 0x7F ~ 25.4 mA.
// Tuning rule: look at the DC level of each channel in the Serial Monitor / log. Aim for about
// 60k-150k counts (25-57 % of the 18-bit full scale 262143) so that a firmer press or a change in
// room light cannot saturate the ADC. Keep Red DC roughly equal to IR DC. If Red DC > 180k: lower
// LED_CURRENT_RED. If Red DC < 40k and the Red pulse is still tiny: raise it in steps of 0x10 (max 0xFF = 50 mA).
// NOT COMPILED by the agent: the user must verify (setPulseAmplitudeRed/IR are SparkFun MAX30105 methods).
const uint8_t  LED_CURRENT_IR  = 0x3F;   // IR LED current (IR was clean on the forehead: +-50 counts)
const uint8_t  LED_CURRENT_RED = 0x7F;   // Red LED current (about 2x IR, see the comment above)
const uint8_t  SAMPLE_AVERAGE  = 1;      // 1 = no on-chip averaging
const uint8_t  LED_MODE        = 2;      // 2 = Red + IR (3 = Red + IR + Green, MAX30105 only)
const int      SAMPLE_RATE     = 100;    // Hz (50,100,200,400,800,1000,1600,3200)
const int      PULSE_WIDTH     = 411;    // us (69,118,215,411) -> 411 = 18-bit resolution
const int      ADC_RANGE       = 16384;  // nA full scale (2048,4096,8192,16384)
const uint32_t I2C_CLOCK_HZ    = 400000; // I2C 400 kHz

const char*    BLE_NAME        = "PPG-Logger";
const uint32_t SERIAL_BAUD     = 115200;

const uint8_t  BATCH_LINES     = 6;     // lines per BLE write
const uint32_t BATCH_FLUSH_MS  = 60;    // flush a partial batch after this long
const uint32_t IMU_INTERVAL_MS = 100;    // accelerometer line period
const uint32_t SENSOR_RETRY_MS = 2000;   // retry interval if the MAX3010x is not found
const uint32_t BATT_INTERVAL_MS = 1000;  // battery line period

// ---- Battery (copied from Erica's battery_imu_ble.ino) ----
#ifndef PIN_VBAT
#define PIN_VBAT 32          // P0.31, battery voltage divider -> ADC
#endif
#ifndef VBAT_ENABLE
#define VBAT_ENABLE 14       // P0.14, LOW = connect divider to ground (enables reading)
#endif
const float DIVIDER_RATIO = 1510.0 / 510.0;   // on-board divider 1 MOhm / 510 kOhm
const float ADC_REF_MV    = 2400.0;           // internal 2.4 V reference (selected in setup)
const float ADC_FULL      = 4096.0;           // 12-bit

// false: Serial prints the same CSV lines that go over BLE (use Serial Monitor).
// true : Serial prints "IR:<v>,Red:<v>" only, for the Arduino Serial Plotter.
const bool     SERIAL_PLOTTER_FORMAT = false;
// =======================================================================

BLEUart bleuart(1024);            // larger TX FIFO so write() does not stall the sensor loop
                                  // (UNVERIFIED: FIFO-depth constructor argument assumed
                                  //  supported by the installed Seeed nRF52 core)
MAX30105 sensor;
LSM6DS3 imu(I2C_MODE, 0x6A);      // on-board IMU of the XIAO Sense
bool imuOK = false;
bool sensorOK = false;

uint32_t sampleCount = 0;
uint32_t lastImuMs = 0;
uint32_t lastRetryMs = 0;
uint32_t lastBattMs = 0;

// ---- BLE batch buffer ----
char     batchBuf[512];
size_t   batchLen = 0;
uint8_t  batchLines = 0;
uint32_t batchStartMs = 0;

// ---------------------------------------------------------------------------------
void setStatusLed(bool connected) {
#ifdef LED_BLUE
  digitalWrite(LED_BLUE, connected ? LOW : HIGH);   // XIAO LEDs are active LOW
#endif
}

void onConnect(uint16_t conn_handle) {
  Serial.println("BLE: connected");
  setStatusLed(true);
}

void onDisconnect(uint16_t conn_handle, uint8_t reason) {
  Serial.print("BLE: disconnected, reason 0x");
  Serial.println(reason, HEX);
  setStatusLed(false);
}

// ---------------------------------------------------------------------------------
// Send the pending batch. Never blocks on a missing connection: if nobody is
// connected the data is simply dropped (the PC sees the gap in "count").
void flushBatch() {
  if (batchLen == 0) return;
  if (Bluefruit.connected()) {
    bleuart.write((const uint8_t*)batchBuf, batchLen);
  }
  batchLen = 0;
  batchLines = 0;
}

void queueLine(const char* line, size_t len) {
  if (batchLen + len > sizeof(batchBuf)) flushBatch();
  if (batchLines == 0) batchStartMs = millis();
  memcpy(batchBuf + batchLen, line, len);
  batchLen += len;
  batchLines++;
  if (batchLines >= BATCH_LINES) flushBatch();
}

float readBatterymV() {
  // Average 16 readings to smooth ADC noise (takes about 1 ms; the sensor FIFO holds 320 ms)
  uint32_t sum = 0;
  for (int i = 0; i < 16; i++) {
    sum += analogRead(PIN_VBAT);
    delayMicroseconds(50);
  }
  float raw = sum / 16.0;
  float adc_mV = raw * ADC_REF_MV / ADC_FULL;
  return adc_mV * DIVIDER_RATIO;
}

int readCharging() {
#ifdef PIN_CHG
  return digitalRead(PIN_CHG) == LOW ? 1 : 0;   // charge-status line is active LOW
#else
  return -1;                                    // not available in this board core
#endif
}

bool initSensor() {
  if (!sensor.begin(Wire, I2C_SPEED_FAST)) {
    return false;
  }
  // setup(powerLevel, sampleAverage, ledMode, sampleRate, pulseWidth, adcRange)
  // (powerLevel sets Red, IR and Green to the same current, so the channels are set again below.)
  sensor.setup(LED_CURRENT_IR, SAMPLE_AVERAGE, LED_MODE, SAMPLE_RATE, PULSE_WIDTH, ADC_RANGE);
  sensor.setPulseAmplitudeRed(LED_CURRENT_RED);
  sensor.setPulseAmplitudeIR(LED_CURRENT_IR);
  sensor.setPulseAmplitudeGreen(0);            // green LED is not used (LED_MODE 2 = Red + IR)
  sensor.clearFIFO();
  return true;
}

// ---------------------------------------------------------------------------------
void setup() {
  Serial.begin(SERIAL_BAUD);
  // Don't wait for USB: on battery there is no Serial Monitor.
  delay(500);
  Serial.println("--- PPG Logger ---");

#ifdef LED_BLUE
  pinMode(LED_BLUE, OUTPUT);
  digitalWrite(LED_BLUE, HIGH);   // off
#endif

  // --- Battery reading setup (same as Erica's sketch) ---
  // Keep VBAT_ENABLE LOW permanently. Seeed warns that P0.31 can be damaged
  // if P0.14 is HIGH while the battery is charging, so we never set it HIGH.
  pinMode(VBAT_ENABLE, OUTPUT);
  digitalWrite(VBAT_ENABLE, LOW);
#ifdef PIN_CHG
  pinMode(PIN_CHG, INPUT);
#endif
  analogReference(AR_INTERNAL_2_4);   // 2.4 V full scale (4.2 V battery -> ~1.42 V at ADC)
  analogReadResolution(12);

  // --- IMU setup (optional). Done BEFORE the PPG sensor; 400 kHz is (re)applied afterwards. ---
#ifdef PIN_LSM6DS3TR_C_POWER
  pinMode(PIN_LSM6DS3TR_C_POWER, OUTPUT);
  digitalWrite(PIN_LSM6DS3TR_C_POWER, HIGH);   // power the IMU
  delay(10);
#endif
  imuOK = (imu.begin() == 0);
  Serial.println(imuOK ? "IMU: OK" : "IMU: NOT FOUND (accelerometer lines will be skipped)");

  // --- PPG sensor setup ---
  sensorOK = initSensor();
  Wire.setClock(I2C_CLOCK_HZ);    // make sure 400 kHz is active after all begin() calls
  Serial.println(sensorOK ? "MAX3010x: OK" : "MAX3010x: NOT FOUND, check wiring (will keep retrying)");
  if (sensorOK) {
    Serial.print("LED current: IR=0x");  Serial.print(LED_CURRENT_IR, HEX);
    Serial.print("  Red=0x");            Serial.println(LED_CURRENT_RED, HEX);
  }

  // --- OLED (W5), started AFTER the sensor and the IMU; U8g2 may reset the I2C clock, so set it again ---
  oledBegin();
  Wire.setClock(I2C_CLOCK_HZ);
  Serial.println(oledOK ? "OLED: OK (SSD1309 128x64)" : "OLED: NOT FOUND at 0x3C/0x3D (will keep retrying; sampling is not affected)");

  // --- Bluetooth setup (same as Erica's sketch) ---
  Bluefruit.configPrphBandwidth(BANDWIDTH_MAX);
  Bluefruit.begin();
  Bluefruit.setTxPower(4);
  Bluefruit.setName(BLE_NAME);
  Bluefruit.Periph.setConnInterval(6, 12); // 7.5 ms - 15 ms for smooth 100 Hz streaming
  Bluefruit.Periph.setConnectCallback(onConnect);
  Bluefruit.Periph.setDisconnectCallback(onDisconnect);
  bleuart.begin();

  Bluefruit.Advertising.addFlags(BLE_GAP_ADV_FLAGS_LE_ONLY_GENERAL_DISC_MODE);
  Bluefruit.Advertising.addTxPower();
  Bluefruit.Advertising.addService(bleuart);
  Bluefruit.ScanResponse.addName();               // full name goes in the scan response
  Bluefruit.Advertising.restartOnDisconnect(true);
  Bluefruit.Advertising.setInterval(32, 244);     // fast, then slow advertising
  Bluefruit.Advertising.setFastTimeout(30);
  Bluefruit.Advertising.start(0);                 // advertise forever

  Serial.print("BLE: advertising as \"");
  Serial.print(BLE_NAME);
  Serial.println("\"");
}

void loop() {
  uint32_t nowMs = millis();

  if (!sensorOK) {
    // Keep BLE/IMU alive and retry the sensor; do not hang.
    if (nowMs - lastRetryMs >= SENSOR_RETRY_MS) {
      lastRetryMs = nowMs;
      sensorOK = initSensor();
      Wire.setClock(I2C_CLOCK_HZ);
      Serial.println(sensorOK ? "MAX3010x: OK" : "MAX3010x: still not found");
    }
  } else {
    // Drain everything the sensor FIFO holds (FIFO = 32 samples = 320 ms at 100 Hz).
    sensor.check();
    while (sensor.available()) {
      uint32_t tUs = micros();
      uint32_t ir  = sensor.getFIFOIR();
      uint32_t red = sensor.getFIFORed();
      sensor.nextSample();

      char line[48];
      int n = snprintf(line, sizeof(line), "%lu,%lu,%lu,%lu\n",
                       (unsigned long)sampleCount, (unsigned long)tUs,
                       (unsigned long)ir, (unsigned long)red);
      sampleCount++;
      if (n <= 0) continue;
      if (n >= (int)sizeof(line)) n = sizeof(line) - 1;

      if (SERIAL_PLOTTER_FORMAT) {
        Serial.print("IR:");   Serial.print(ir);
        Serial.print(",Red:"); Serial.println(red);
      } else {
        Serial.write((const uint8_t*)line, n);
      }
      queueLine(line, (size_t)n);
    }
  }

  // --- Accelerometer line about every 100 ms (optional) ---
  if (imuOK && (nowMs - lastImuMs >= IMU_INTERVAL_MS)) {
    lastImuMs = nowMs;
    int ax = (int)(imu.readFloatAccelX() * 1000.0);
    int ay = (int)(imu.readFloatAccelY() * 1000.0);
    int az = (int)(imu.readFloatAccelZ() * 1000.0);

    char line[64];
    int n = snprintf(line, sizeof(line), "A,%lu,%d,%d,%d\n",
                     (unsigned long)sampleCount, ax, ay, az);
    if (n > 0) {
      if (n >= (int)sizeof(line)) n = sizeof(line) - 1;
      if (!SERIAL_PLOTTER_FORMAT) Serial.write((const uint8_t*)line, n);
      queueLine(line, (size_t)n);
    }
  }

  // --- Battery line once per second ---
  if (nowMs - lastBattMs >= BATT_INTERVAL_MS) {
    lastBattMs = nowMs;
    char line[48];
    int n = snprintf(line, sizeof(line), "B,%lu,%d,%d\n",
                     (unsigned long)sampleCount, (int)readBatterymV(), readCharging());
    if (n > 0) {
      if (n >= (int)sizeof(line)) n = sizeof(line) - 1;
      if (!SERIAL_PLOTTER_FORMAT) Serial.write((const uint8_t*)line, n);
      queueLine(line, (size_t)n);
    }
  }

  // --- Flush a partial batch so latency stays below BATCH_FLUSH_MS ---
  if (batchLines > 0 && (millis() - batchStartMs >= BATCH_FLUSH_MS)) {
    flushBatch();
  }

  // --- OLED (W5). The sensor FIFO was drained above; this does at most ONE short job per pass
  //     (see oled_ui.h): read the BLE RX bytes, then send one 128-byte page OR draw a frame into RAM. ---
  oledPollRx(bleuart, nowMs);
  oledTick(nowMs, sensorOK);

  // --- OLED diagnostics on USB Serial every 5 s (not in the Serial Plotter format) ---
  static uint32_t lastOledDiagMs = 0;
  if (!SERIAL_PLOTTER_FORMAT && nowMs - lastOledDiagMs >= 5000) {
    lastOledDiagMs = nowMs;
    Serial.print("OLED: ok=");        Serial.print(oledOK ? 1 : 0);
    Serial.print(" frames=");         Serial.print(oledFrames);
    Serial.print(" rx_lines=");       Serial.print(oledRxLines);
    Serial.print(" rx_bad=");         Serial.print(oledRxBad);
    Serial.print(" max_page_us=");    Serial.println(oledMaxPageUs);
    oledMaxPageUs = 0;
  }

  delay(2);   // yield; the sensor FIFO holds 320 ms of data so this is safe
}

