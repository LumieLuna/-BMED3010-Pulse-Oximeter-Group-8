# PPG capture and analysis tooling

A clean, timestamped way to find out whether the "not a PPG signal" problem comes from the **hardware** or from the **software**.

```
 MAX30102 + XIAO nRF52840 Sense             Windows PC
┌────────────────────────────┐  Bluetooth LE  ┌─────────────────────┐  CSV   ┌───────────────────┐
│ firmware\ppg_logger        │ (Nordic UART)  │ tools\ppg_capture   │ ─────► │ logs\ppg_log_*.csv│
│  raw IR/Red at 100 Hz      │ ─────────────► │  saves every sample │        └─────────┬─────────┘
│  also prints to USB Serial │                └─────────────────────┘                  ▼
└────────────────────────────┘                                              ┌───────────────────┐
                                                                            │ tools\ppg_view    │
                                                                            │ plots + verdict   │
                                                                            └───────────────────┘
```

| Part | File | What it does |
|---|---|---|
| Firmware | `firmware\ppg_logger\ppg_logger.ino` | Reads the sensor FIFO correctly, sends `count,t_us,ir,red` lines over BLE and USB Serial. |
| Capture | `tools\ppg_capture.py` | Connects over BLE, saves a CSV, prints a status line every second. |
| Viewer | `tools\ppg_view.py` | Plots the CSV, filters it, finds pulse peaks and prints a verdict. |
| Demo data | `tools\make_demo_logs.py` | Makes FAKE logs so you can test the viewer without hardware. |
| Live website | `web\server.py` (+ `web\dsp.py`, `web\static\`) | Real-time page in Chrome: BPM, SpO2 (uncalibrated), status, battery, IR/Red pulse, movement. See **Part F**. |
| OLED (W5) | `firmware\ppg_logger\oled_ui.h` | BPM / SpO2 / status on the 128x64 OLED; the PC sends the values back over Bluetooth. See **Part G**. |

Everything here is new. The teammates' `PulseOximeter-main` and Erica's folder are not modified.

> **Status (read this first)**
> - The user compiled the firmware, uploaded it, recorded over Bluetooth and viewed real finger-on recordings: a clear PPG was seen (verdict `PPG OK`, about 72-75 BPM).
> - The viewer and the capture parser were first tested with synthetic data (Part A).
> - Measured sample rate on our board is about 104 Hz, not exactly 100 Hz. The viewer now measures it from the file by default.
> - Every threshold in the viewer is a heuristic; only a few real recordings have been checked.
> - **SpO2 is UNCALIBRATED.** There is no reference oximeter, so treat every SpO2 number as a placeholder.

---

## Part A - Test the PC tools without hardware (about 10 minutes)

Do this first. It proves that Python and the viewer work.

### A1. Open PowerShell in the right folder
```powershell
cd "C:\Users\PLC1\Downloads\HKU\Course\Year 3\Semester 1\BMED3010 - Intergrated Project\Coding"
```

### A2. Create the Python environment (once)
A virtual environment is a private box of Python packages. Use a separate one for PPG, not Erica's.
```powershell
python -m venv PPG\.venv
PPG\.venv\Scripts\Activate.ps1
pip install -r PPG\requirements.txt
```
- If PowerShell refuses to run `Activate.ps1`, run `Set-ExecutionPolicy -Scope Process -ExecutionPolicy RemoteSigned` first, then try again.
- After activation the prompt starts with `(.venv)`. **Every new PowerShell window needs the activate line again.**
- If another `.venv` (for example Erica's) is already active, run `deactivate` first, then activate the PPG one.
- Check which Python you are using with `python -c "import sys; print(sys.executable)"`. The path should contain `PPG\.venv`.

### A3. Make fake test recordings
```powershell
python PPG\tools\make_demo_logs.py
```
This creates five files in `PPG\logs\` (each is 30 s at 100 Hz):

| File | What it simulates | Expected verdict |
|---|---|---|
| `demo_contact_on.csv` | clean pulse at 72 BPM | `PPG OK` |
| `demo_contact_off.csv` | no finger, tiny values | `NO CONTACT` |
| `demo_no_pulse.csv` | high light level but no pulse | `NO PULSATILE COMPONENT ...` |
| `demo_motion.csv` | pulse plus shaking in the middle | `PPG OK`, with an orange motion band |
| `demo_with_loss.csv` | pulse with two chunks of samples missing | `PPG OK`, 90 samples lost |

### A4. Open the viewer on each one
```powershell
python PPG\tools\ppg_view.py PPG\logs\demo_contact_on.csv
```
A window opens with the plots, and the text report is printed in PowerShell. Close the window to return to the prompt. Repeat for the other four files and check each verdict against the table.

To save a picture instead of opening a window:
```powershell
python PPG\tools\ppg_view.py PPG\logs\demo_contact_on.csv --save demo.png --no-show
```

### A5. Try Erica's battery CSV
```powershell
python PPG\tools\ppg_view.py "Erica battery test\battery_log_20261122_021536.csv"
```
This file has no PPG data. The viewer says so and plots every column (battery, accelerometer) against time.

**Part A passes if** the five verdicts match the table and no Python error appears.
(These checks already passed when this README was written. Re-running them on your PC confirms your setup.)

---

## Part B - Compile and upload the firmware (needs the board)

### B1. Install the Arduino pieces (once)
1. Arduino IDE > Tools > Board > Boards Manager: **Seeed nRF52 Boards** (the normal one, NOT "Seeed nRF52 mbed-enabled Boards").
2. Sketch > Include Library > Manage Libraries, then install both:
   - **SparkFun MAX3010x Pulse and Proximity Sensor Library** (works for the MAX30102 too)
   - **Seeed Arduino LSM6DS3** (the same one Erica used; this is the on-board motion sensor)

### B2. Check the wiring
MAX30102 module to XIAO (default I2C pins):

| MAX30102 | XIAO |
|---|---|
| VIN / VCC | 3V3 |
| GND | GND |
| SDA | D4 (SDA) |
| SCL | D5 (SCL) |

Leave INT unconnected; this firmware does not use it.

### B3. Compile and upload
1. Open `PPG\firmware\ppg_logger\ppg_logger.ino` in the Arduino IDE.
2. Tools > Board > Seeed nRF52 Boards > **Seeed XIAO nRF52840 Sense**. Choose the right COM port.
3. Click Verify (the tick), then Upload (the arrow).

If the compiler complains:
- `BLEUart bleuart(1024);` errors out: change it to `BLEUart bleuart;`. Nothing else changes.
- `LSM6DS3.h` or `MAX30105.h` not found: install the matching library from B1.

### B4. Check it on USB (no Bluetooth needed)
Open Tools > Serial Monitor at **115200 baud**. You should see something like:
```
--- PPG Logger ---
IMU: OK
MAX3010x: OK
BLE: advertising as "PPG-Logger"
0,5012345,61234,48120
1,5022345,61240,48131
2,5032345,61229,48118
...
```
Check these three things:
1. `MAX3010x: OK` is shown. If it says `NOT FOUND`, re-check the wiring. The firmware retries every 2 s.
2. The first number (`count`) goes up by exactly **1** on every line.
3. About **100 lines per second** scroll past. Lines starting with `A,` are accelerometer lines (about 10 per second).

Put your finger on the sensor. The 3rd number (IR) should jump to a much bigger value, typically above 50000 (a rough guess). It should wobble slightly with each heartbeat.

For a quick live graph, set `SERIAL_PLOTTER_FORMAT = true` near the top of the sketch, upload, and open Tools > Serial Plotter. Set it back to `false` before capturing over Bluetooth.

The blue LED turns on when a PC is connected over Bluetooth.

**Part B passes if** `count` goes up by 1 at about 100 lines/s and IR rises with a finger on.

---

## Part C - Record over Bluetooth

1. Close the Arduino Serial Monitor/Plotter (not needed for Bluetooth; it is simplest to have only one thing talking to the board).
2. Power the board from USB or a battery. Make sure Windows Bluetooth is ON. You do NOT need to pair the board in Windows settings.
3. In PowerShell (PPG environment active, `Coding` folder):
   ```powershell
   python PPG\tools\ppg_capture.py
   ```
4. Expected messages: `Scanning for 'PPG-Logger'...`, then `Found PPG-Logger ...`, then `CONNECTED`.
5. Once a second you get a status line like:
   ```
   [12:00:01] CONNECTED | 100 samples/s | lost 0 (total 0) | IR 61234 Red 48120 | DC IR 61100 Red 48050 | bad lines 0
   ```
   - `samples/s` should be about 100.
   - `lost` should stay near 0.
   - A warning is appended for: IR DC under 20000 (no finger?), a zero value, saturation (262143) or no data.
6. Rest your finger on the sensor, keep still for **30 s**, then press **Ctrl+C**.
7. The summary and the file name are printed. The file is `PPG\logs\ppg_log_YYYYMMDD_HHMMSS.csv` and should have about 3000 rows.

**Part C passes if** you get about 3000 rows and a lost count near 0.

Troubleshooting:

| Symptom | What to try |
|---|---|
| `Not found. Is the XIAO powered...` forever | Is the board powered? Close other apps connected to it (phone BLE apps). Reset the board. |
| `Connection error` messages | Reset the board and restart the script. Move the board closer to the PC. |
| `samples/s` clearly below 100 or `lost` keeps growing | Move closer to the PC and tell me the numbers; the firmware batching may need tuning. |
| `bad lines` keeps growing | Copy a few lines from the Serial Monitor so the format can be compared. |
| `ModuleNotFoundError` | The PPG environment is not active (see A2). |


---

## Part D - Look at the recording

```powershell
python PPG\tools\ppg_view.py PPG\logs\ppg_log_YYYYMMDD_HHMMSS.csv
```
(Use your real file name. Tip: type `PPG\logs\ppg_` and press Tab.)

### What the window shows (top to bottom)
1. **Raw IR (red) and Red (blue)**, each with its own y-axis. Black x marks = zero or saturated samples.
2. **Filtered IR**: a 0.5-5 Hz band-pass (order 4, zero-phase). Black triangles = detected heartbeats. With a good finger you see a regular wave.
3. **BPM** from the time between peaks. It should be fairly steady.
4. **SpO2 estimate (UNCALIBRATED)** per 5 s window. Not a medical value.
5. **Accelerometer magnitude** (only if the file has accelerometer data). Orange = motion.
6. **Right side**: the power spectrum of the filtered IR. A real pulse gives one clear peak inside the green band (0.8-2.5 Hz = 48-150 beats/min). The verdict is printed at the top right.

### The verdicts
| Verdict | Meaning | What to do |
|---|---|---|
| `PPG OK` | Periodic signal with a pulse-like frequency and enough amplitude. | Good. The hardware and the sampling work. |
| `NO CONTACT` | Mean IR below 20000, or mostly zero. | Put the finger on, or check the sensor and wiring. |
| `NO PULSATILE COMPONENT (check hardware: LED current, contact, ambient light)` | Light is detected but there is no clear pulse. | Try the Part E experiments: more or less pressure, LED current, shield from room light. |
| `TOO SHORT` | Fewer than 300 samples. | Record at least 10 s. |

Also check the text report: `Gaps in count` and samples lost (Bluetooth losses), `Sample rate used` / `Effective rate` (measured from the file; about 104 Hz on our board; `--fs <value>` overrides it), `Saturated samples` (should be about 0), `AC/DC` (below 0.1% means a very weak signal), and the motion percentage.

Note on polarity: more blood under the sensor means MORE light absorbed, so the raw ADC value goes DOWN at each heartbeat. The filtered plot is therefore flipped by default so that the heartbeat peaks point UP, like a normal PPG (fast rise, slower fall). Use `--no-invert` to see the raw polarity.

Other options:
```powershell
python PPG\tools\ppg_view.py <csv> --no-invert                    # do not flip the filtered signal
python PPG\tools\ppg_view.py <csv> --fs 104 --save result.png     # force a sample rate, also save a picture
python PPG\tools\ppg_view.py <csv> --save result.png --no-show    # picture only, no window
python PPG\tools\ppg_view.py <csv> --time t_us                    # use the firmware timestamp as the clock
```

---

## Part E - Experiment matrix (this settles "hardware or software?")

Each run is about 30 s. Use `ppg_capture.py` to record and `ppg_view.py` to get the verdict. Write the results in the table. To change the LED current, edit `LED_CURRENT` at the top of the `.ino` file (for example `0x1F` low, `0x3F` default, `0x7F` high), then upload again.

| # | Condition | CSV file name | Verdict | Mean IR DC | AC/DC IR (%) | Peak BPM | Notes |
|---|---|---|---|---|---|---|---|
| a | Finger OFF (sensor open to the room) | | | | | | |
| b | Finger ON, light pressure | | | | | | |
| c | Finger ON, firm pressure | | | | | | |
| d1 | Finger ON, LED current low (`0x1F`) | | | | | | |
| d2 | Finger ON, LED current high (`0x7F`) | | | | | | |
| e | Finger ON, finger moving | | | | | | |
| f1 | Finger ON, board powered by USB | | | | | | |
| f2 | Finger ON, board powered by battery | | | | | | |

How to read the table:
- If (b) or (c) give **PPG OK**, the hardware and the new capture pipeline work. Then the problem was in the old software chain.
- If **every** finger-on run gives NO PULSATILE COMPONENT while the IR DC is high and nothing is saturated, suspect the hardware: contact, ambient light, LED current, sensor module, or wiring.
- If IR is saturated (262143), lower the LED current. If IR DC is very low with a finger on, raise it.
- (e) should show clear motion in the accelerometer plot. This shows how much motion hurts the signal.
- (f1) versus (f2) shows whether the USB supply adds noise.

Do not call it a hardware or a software fault without these numbers.

---

## Part F - Live website (real-time PPG, heart rate, movement, battery)

The website shows the pulse signal live in your browser. One Python program (`web\server.py`) talks to the board over Bluetooth, does all the signal processing and serves the page at `http://localhost:8000`.

```
 XIAO + MAX30102  --Bluetooth-->  web\server.py (this PC)  --WebSocket-->  Chrome page
                                   also saves logs\ppg_log_*.csv
```

What the page shows (one screen, no scrolling):
- Dark "mining telemetry console" look. **Left sidebar** with three cards: **Heart rate (BPM)**, **SpO2 (uncalibrated: a placeholder formula, NOT a medical value)**, **Signal status**. There is no battery card, no sampling-rate card and no help button any more (samples/s, lost and bad lines are printed in the server console; the firmware may still send the `B,...` line, the page ignores it). The page uses **VT323** (pixel terminal font) for the header and the big numbers and **Share Tech Mono** for all small text and the graph labels (font files in `PPG\web\static\fonts`, no internet needed).
- **Right panel** with two stacked charts, 10 s wide, newest sample on the RIGHT edge, scrolling to the left: **IR pulse (cyan, top, about 65 % of the height)** and **Motion** (accelerometer, in mg, amber, bottom, about 35 %). The Red channel is not drawn, but it is still measured and used for SpO2.
- The pulse is drawn "textbook style" (systole up): each heartbeat rises steeply on the left, reaches a sharp peak, then falls more slowly on the right, often with a small bump (the dicrotic notch). Dots mark detected beats. The IR graph has no horizontal grid and no zero line. The plotted signal is smoothed for display only (Savitzky-Golay, IR 21 points / Red 25 points, polynomial order 4, about 0.12 s delay) and drawn as smooth curves; BPM and SpO2 are calculated from the unsmoothed band-passed signal.
- **Where to wear it:** the sensor is worn on the **forehead, just above the right eyebrow** (reflectance sensing), not on a finger. Keep it snug and still. On the forehead the pulse is much weaker than on a finger (AC/DC about 0.17 % versus about 1 %).

Status words: `NO CONTACT` (sensor not seated on the skin), `ACQUIRING` (about 3 s of filter warm-up), `STABLE` (clean pulse), `MOTION ARTIFACT` (movement detected by the accelerometer or by a sudden huge signal; heartbeats are not counted and BPM / SpO2 are put on hold, last valid values stay grey for up to 5 s), `WEAK SIGNAL` (no steady pulse), `SATURATED`, `DISCONNECTED`, `RECONNECTING`. (Older versions said `GOOD`, `SETTLING`, `MOTION`, `POOR SIGNAL`.)

### F1. One-time setup (skip if Part A worked)
```powershell
cd "C:\Users\PLC1\Downloads\HKU\Course\Year 3\Semester 1\BMED3010 - Intergrated Project\Coding"
PPG\.venv\Scripts\Activate.ps1
pip install -r PPG\requirements.txt
```
`requirements.txt` now also has `fastapi`, `uvicorn` and `websockets` (the web server). Check: `python -c "import sys; print(sys.executable)"` must print a path with `PPG\.venv`.

### F2. Try it WITHOUT the board (replay mode) - do this first
Replay plays a saved recording back in real time through exactly the same program, so you can check the page before touching hardware.
```powershell
python PPG\web\server.py --replay PPG\logs\ppg_log_20261122_190524.csv --loop
```
1. Wait for the line `Open http://localhost:8000`.
2. Open **Chrome** and go to `http://localhost:8000`.
3. The orange chip at the top says `REPLAY of a recording (not live)`. After about 5 s you should see about 75 BPM and the status `STABLE`.
4. Motion example: run `python PPG\tools\make_demo_logs.py` once, then replay `PPG\logs\demo_motion.csv --loop`. Between 12 s and 18 s of each loop the status turns `MOTION ARTIFACT`.
5. Stop with **Ctrl+C** in PowerShell.

Options: `--speed 2` (twice as fast), `--port 8001` (another port), `--help`. By default the page is reachable from this PC only.

### F3. Re-flash the XIAO nRF52840 (needed once, to add the battery line)
The firmware `PPG\firmware\ppg_logger\ppg_logger.ino` now also sends a battery line `B,count,batt_mV,charging` once per second. **The agent cannot compile Arduino code, so this change has NOT been compiled by the agent: you must compile it. If the compiler complains, copy the message to me.**

1. **Battery wiring (the "battery line").** Connect a single-cell (3.7 V) LiPo to the battery pads on the BACK of the XIAO: **BAT+** to the red wire, **BAT-** to the black wire. Check the polarity twice (reversed polarity can destroy the board) and do not short the pads. The board charges the battery whenever USB is plugged in. The page does not show the battery any more; everything else works with or without one.
2. Close everything that talks to the board: the Arduino Serial Monitor/Plotter and any `ppg_capture.py` / `server.py` window.
3. Plug the XIAO into the PC with a USB **data** cable.
4. Arduino IDE > open `PPG\firmware\ppg_logger\ppg_logger.ino`.
5. Tools > Board > Seeed nRF52 Boards > **Seeed XIAO nRF52840 Sense** (NOT the "mbed-enabled" boards). Tools > Port > the XIAO's COM port.
6. Click **Verify** (tick). Known fixes (same as Part B3): if `BLEUart bleuart(1024);` fails, change it to `BLEUart bleuart;`; if `LSM6DS3.h` or `MAX30105.h` is missing, install the libraries from B1.
7. Click **Upload** (arrow). If the upload fails or the port disappears, **double-click the small RESET button** on the XIAO (the LED pulses = bootloader mode), choose the new port and upload again.
8. Tools > Serial Monitor at 115200 baud. You should see `MAX3010x: OK`, `BLE: advertising as "PPG-Logger"`, many `count,t_us,ir,red` lines, about 10 `A,...` lines per second and **one `B,count,mV,charging` line per second**.
   - With a LiPo connected, `mV` should be about 3300-4200 (for example `B,5230,3870,0`). The battery code is copied from Erica's sketch (divider 1510/510, 2.4 V reference); it was not re-measured on this board, so compare once with a multimeter.
   - `charging`: `1` charging, `0` not charging, `-1` unknown (the board core may not expose the charge pin).
9. Close the Serial Monitor again (only one program may use the board at a time).

### F3b. Red / IR LED current for the forehead (changed after the live forehead test)
Measured on the forehead (above the right eyebrow): AC/DC only about 0.17 % (finger: about 1.09 %); IR was clean (+-50 counts) but the Red pulse was about 5x weaker and noisier (+-10 counts), so SpO2 stuck at 100 %. In the recent logs the DC level was IR about 58k and Red about 33k counts (full scale 262143), i.e. Red was both dimmer and sat lower in the ADC range.
- The firmware used one current for both LEDs. It now has two constants: `LED_CURRENT_IR = 0x3F` (about 12.6 mA, unchanged) and `LED_CURRENT_RED = 0x7F` (about 25 mA, 2x). The LEDs are set with `setPulseAmplitudeRed()` / `setPulseAmplitudeIR()` after `sensor.setup(...)`.
- Why 2x and not more: the Red DC should rise from about 33k to about 65k (close to IR, about 25 % of full scale), which is far from saturation (262143) and leaves headroom for a firmer press or more room light. The Red pulse then grows about 2x in counts, which also halves the relative noise of the Red channel.
- How to tune it (UNVERIFIED on your board, check the numbers): after flashing look at the IR and Red values in the Serial Monitor or the log. Target a DC of about 60k-150k for both channels. Red DC above about 180k: lower `LED_CURRENT_RED`. Red DC below about 40k with a still tiny Red pulse: raise it in steps of `0x10`. The page status `SATURATED` means a sample hit 262143.
- The ADC range (16384 nA), pulse width (411 us) and sample rate were NOT changed. This change is NOT COMPILED by the agent: you must verify it. Power use rises slightly with the higher Red current.

### F4. Live test over Bluetooth
1. Power the board (USB or battery). Windows Bluetooth must be ON. You do NOT pair the board in Windows settings.
2. Make sure nothing else is connected to the board: close `ppg_capture.py`, phone BLE apps (nRF Connect etc.) and the Arduino Serial Monitor.
3. In PowerShell (PPG environment active, `Coding` folder):
   ```powershell
   python PPG\web\server.py
   ```
4. Expected console lines: `Scanning for 'PPG-Logger'...`, `Found PPG-Logger ...`, `CONNECTED`, then a status line every 5 s such as `connected STABLE BPM 74 ... | 100 samples/s fs 104 | lost 0 bad 0`.
5. Open Chrome at `http://localhost:8000`. The chip at the top must say `LIVE (Bluetooth)` (green).
6. Wear the sensor on the **forehead, just above the right eyebrow**, snug but not tight, and keep your head still. Within about 5 s: status `ACQUIRING`, then `STABLE`, BPM about 60-90 at rest. The IR chart (top) should show regular pulses that rise steeply and fall slowly. (The Red channel is no longer drawn, but it is still measured and used for SpO2.)
7. Check the page and the console:
   - Console status line: about 100 samples/s (measured fs about 104 Hz); `lost` and `bad` should stay near 0 when the board is close to the PC.
   - **Motion** chart stays near 0 at rest. Move your head: the status goes to `MOTION ARTIFACT`, the amber band appears, BPM/SpO2 turn grey and come back a few seconds after you stop.
   - Lift the sensor off the skin: `NO CONTACT`. Switch the board off: after 3 s the red banner `No telemetry from the board` appears, and the page reconnects by itself when the board is back.
8. Press **Ctrl+C** to stop. The recording is saved as `PPG\logs\ppg_log_YYYYMMDD_HHMMSS.csv` (same format as `ppg_capture.py`), so `python PPG\tools\ppg_view.py <that file>` still works. Use `--no-log` if you do not want a file.

**Please send back:** a screenshot of the page with the sensor on your forehead, and the last few console lines (BPM, `samples/s`, `lost`, `bad lines`). Compare the BPM with your own pulse (count for 15 s, times 4) or a smartwatch. SpO2 cannot be checked (no reference oximeter).


### F5. Screen size and browser tips
- The page always fits ONE screen: no vertical scrolling, down to a page area of about 1280 x 560 px (tested in headless Edge; not yet seen by you in real Chrome). If it feels cramped press **F11** (full screen) or **Ctrl + minus** (zoom out).
- Keep the tab visible: browsers slow down hidden tabs, and the chart then jumps ahead when you come back.

### F6. Troubleshooting (website)
| Symptom | What to try |
|---|---|
| `ModuleNotFoundError: fastapi` / `bleak` | The PPG environment is not active (F1). |
| `[Errno 10048]` / port already in use | An old server window is still running: press Ctrl+C there, or use `--port 8001` and open `http://localhost:8001`. |
| Page says "Connecting to the local server..." | `server.py` is not running, or you used another port. |
| Console repeats `Not found. Is the XIAO powered...` | Board off or too far; another program (phone app, `ppg_capture.py`, Serial Monitor) is connected to it; press the board's RESET once. |
| `Connection error` messages | Press RESET on the board, restart `server.py`, move the board closer to the PC. |
| `lost` keeps growing or `samples/s` well below 100 | Bluetooth is weak: move closer, keep the board away from USB 3 hubs and Wi-Fi routers. Tell me the numbers. |
| `bad lines` keeps growing | Bluetooth packets are being cut. Corrupted lines are rejected, so BPM stays valid; same advice as above. |
| Status `SATURATED` | Too much light: lower `LED_CURRENT_RED` / `LED_CURRENT_IR` in the `.ino` and re-flash. |
| `WEAK SIGNAL` / `NO CONTACT` with the sensor on the forehead | Press the sensor flat on the skin above the right eyebrow with a headband, keep still, shield from strong room light. |
| SpO2 stuck at 100 % | The Red pulse is too weak (forehead). Raise `LED_CURRENT_RED` (F3b) and re-flash. SpO2 is uncalibrated anyway. |

---

## Part G - OLED on the device (W5: BPM, SpO2, status on the 128x64 screen)

The small OLED on the helmet unit shows **heart rate (BPM)**, **SpO2 (uncalibrated, marked `*`)** and the **signal status** (`STABLE`, `ACQUIRING`, `MOTION`, `NO CONTACT`, `WEAK SIGNAL`, ...). No battery, no waveform.

```
 PC:  server.py (dsp.py computes BPM / SpO2 / status)
        |  one short line, 1-2 times per second:  O,74,98,3,0\n   (Bluetooth UART RX)
        v
 XIAO nRF52840:  oled_ui.h reads the line and draws it  ->  OLED (SSD1309, I2C D4/D5)
```

**Important: the PC must be running `server.py` for the numbers.** The board does NOT compute BPM / SpO2 itself; it only displays what the PC sends back. This keeps the validated algorithm (`dsp.py`) as the single source of truth (the plan's alternative, porting it to C++ for stand-alone use, is a possible later step). Without the PC the OLED shows `NO PC LINK`.

Screen layout (128 x 64 pixels):
```
   BPM   |  SpO2 %*          <- small labels (* = uncalibrated; "HOLD" = last valid value, not updating)
   74    |   98              <- big numbers (two bars "--" when there is no value)
 [ STABLE ]                  <- status bar: outlined = OK, filled white with dark text = needs attention
```

### G1. Wiring (the OLED shares the I2C bus with the MAX30102)
Both devices are wired in PARALLEL to the same two XIAO pins. Unplug USB and battery while you wire.

| OLED module (yy_m242oled) | XIAO nRF52840 | Shared with |
|---|---|---|
| GND | GND | MAX30102 GND |
| VCC / VDD | 3V3 | MAX30102 VIN |
| SDA | **D4** (SDA) | MAX30102 SDA |
| SCL | **D5** (SCL) | MAX30102 SCL |

1. On the perf board find the existing MAX30102 wires on **D4** (SDA), **D5** (SCL), **3V3** and **GND**.
2. Connect the OLED's **SDA** to the same **D4** line (same pad or rail; do NOT cut or move the MAX30102 wire).
3. Connect the OLED's **SCL** to the same **D5** line.
4. Connect the OLED's **VCC** to **3V3** and its **GND** to **GND**.
5. Do not add extra pull-up resistors: the MAX30102 board and the OLED module normally have their own.
6. Address jumper on the module (`0x78` / `0x7A`): leave it on `0x78` (= `0x3C`). The firmware also tries `0x3D`. If the module has `RES` / `CS` / `DC` pins (7-pin SPI-style module), it is set for SPI and its back needs the I2C resistor setting (see its data sheet); this guide assumes it is used as an I2C module (UNVERIFIED for your exact module).
7. Check twice: no short between 3V3 and GND, SDA and SCL not swapped.

Bus addresses: MAX30102 `0x57`, OLED `0x3C`, on-board IMU `0x6A` (no collision).

### G2. Install the library (once)
Arduino IDE > Sketch > Include Library > Manage Libraries > search **U8g2** (by *oliver*) > Install. (This PC already has U8g2 2.36.19; the firmware was compiled against it.)
### G3. Flash
1. Close the Serial Monitor and any `server.py` / `ppg_capture.py` window.
2. Open `PPG\firmware\ppg_logger\ppg_logger.ino`. The Arduino IDE shows the new file `oled_ui.h` as a second tab (it must stay in the same folder).
3. Tools > Board > Seeed nRF52 Boards > **Seeed XIAO nRF52840 Sense** (the Plus variant is also fine). `BLEUart bleuart(1024);` stays as it is.
4. Verify, then Upload (double-click RESET if the port disappears, as in F3).
5. Serial Monitor at 115200 baud: you should see `MAX3010x: OK`, then `OLED: OK (SSD1309 128x64)`, and every 5 s a line such as
   `OLED: ok=1 frames=3 rx_lines=0 rx_bad=0 max_page_us=3900`. Right after boot the OLED shows `NO PC LINK`.
   - `max_page_us` is the longest single I2C transfer to the screen (one 128-byte page). Expect a few thousand microseconds; the sensor FIFO tolerates about 300 000 us.
6. Close the Serial Monitor, then start the server as in F4: `python PPG\web\server.py`. Within about a second of `CONNECTED` the OLED shows `ACQUIRING`, then `STABLE` with BPM and SpO2 when the sensor sits on the forehead.

If the OLED stays blank or garbled:
- Serial says `OLED: NOT FOUND` -> check SDA / SCL / 3V3 / GND, the soldering, and that the module is used as I2C.
- Serial says `OLED: OK` but the screen is blank, shifted, or has a dark line -> in `oled_ui.h` change `U8G2_SSD1309_128X64_NONAME0_F_HW_I2C` to `U8G2_SSD1309_128X64_NONAME2_F_HW_I2C` (fallback init sequence, same chip) and re-flash.
- The MAX30102 stops working after adding the OLED (`MAX3010x: NOT FOUND`) -> wiring / pull-up problem on the shared bus; disconnect the OLED to confirm.

### G4. How the PPG sampling is protected (and what to verify)
- The screen is redrawn at most **2 times per second** and only when a value or the status changed (plus a refresh every 5 s).
- A frame (1024 bytes) is sent **one 128-byte page per `loop()` pass** (8 passes) and `loop()` drains the MAX30102 FIFO on every pass, so the sensor waits at most one page transfer (a few ms) while its FIFO holds about 300 ms.
- U8g2 uses 400 kHz, the same clock as the MAX30102. The BLE side is unchanged (`bleuart(1024)`, same batching); the PC writes about 14 bytes once a second to the RX characteristic.

**Please check on the real board** (the agent could not): run `python PPG\web\server.py` for 2-3 minutes with the OLED connected and compare the 5-second console lines with a run without the OLED:
- `samples/s` about 100 (fs about 104), `lost` stays 0 or hardly grows, `bad` stays 0 or hardly grows, BPM / status as before.
- The OLED shows the same BPM / SpO2 / status as the page (`MOTION ARTIFACT` is shortened to `MOTION`).
If `lost` grows clearly faster than without the OLED: raise `OLED_MIN_INTERVAL_MS` (for example 1000) in `oled_ui.h`, or compare with `OLED_BUS_HZ = 100000`.

### G5. Test without the board
`python PPG\web\test_oled.py` checks the line sent to the board (all status words, at most 2 lines per second, 14 bytes, status codes identical to `oled_ui.h`) against a replay of a real recording.

### G6. Troubleshooting (OLED)
| Symptom | What to try |
|---|---|
| `NO PC LINK` on the OLED | `server.py` is not running / not connected. The board shows this after 4 s without a line; the numbers need the PC. |
| `NO SENSOR` | The MAX30102 is not found (wiring), see B2. |
| Console: `OLED write failed` | Windows could not write to the UART RX characteristic. The PPG stream is not affected. Restart `server.py`; if it repeats, send me the message. |
| `rx_lines=0` stays 0 while the website works | The writes do not arrive. Check that `server.py` printed `CONNECTED` and that no other app holds the board. |
| `rx_bad` grows | Lines were cut or garbled; harmless (the next line replaces it). |

---

## Settings you may want to change

| Where | Name | Meaning |
|---|---|---|
| `oled_ui.h` | `OLED_MIN_INTERVAL_MS`, `OLED_REFRESH_MS`, `OLED_BUS_HZ`, `OLED_CONTRAST` | OLED redraw limit (500 ms = 2 Hz), forced refresh (5 s), I2C clock (400 kHz), brightness. See Part G. |
| `ppg_logger.ino` | `LED_CURRENT_IR`, `LED_CURRENT_RED` | LED brightness, `0x00`-`0xFF` (about 0.2 mA per step). Defaults for the FOREHEAD: IR `0x3F`, Red `0x7F`. See F3b. |
| `ppg_logger.ino` | `SAMPLE_RATE`, `PULSE_WIDTH`, `ADC_RANGE` | Sensor setup (100 Hz, 411 us = 18-bit, 16384 nA). If you change the sample rate, also pass `--fs` to the viewer. |
| `ppg_logger.ino` | `SERIAL_PLOTTER_FORMAT` | `true` = Serial Plotter format, `false` = CSV lines. |
| `ppg_capture.py` | `NO_FINGER_IR` | IR level below which the "no finger?" warning is shown. |
| `ppg_view.py` | the settings block at the top | Filter band, verdict thresholds, motion threshold. |
| `web\dsp.py` | `BAND_HZ`, `FILTER_ORDER` | Live filter (0.3-8 Hz, order 2, causal). It sets the pulse SHAPE on the website; see the comment there before changing it. |
| `web\dsp.py` | the constants block at the top | Finger, beat, motion and quality thresholds of the website (all heuristics). |

## Known limitations and unverified items
- The firmware has been run on the real board by the user (a clear PPG was recorded). Whether `BLEUart bleuart(1024)` was kept or changed to `BLEUart bleuart;` was not reported.
- The filtered plot is polarity-flipped by default (peak = more blood). The user's "flip" request was read as a polarity flip; the "time flows right to left" part is a property of the real-time website (newest sample enters on the right and scrolls left), see `AGENT_PLAN.md`.
- The two OLDER logs (`ppg_log_20261122_175239.csv`, `ppg_log_20261122_182952.csv`) contain corrupted lines (for example `count` of 110 million, accel of 108 million) from Bluetooth losses cutting lines in half; the capture parser accepted them. The viewer is not hardened against this yet (see `AGENT_PLAN.md`).
- `t_us` is the time the sample was read from the sensor FIFO. Samples read together get nearly the same value, so the viewer uses `count / fs` as its clock by default.
- If the Bluetooth link drops, the firmware keeps sampling and the PC sees the gap in `count`.
- The verdict thresholds (IR DC 20000, AC/DC 0.1%, pulse band 0.8-2.5 Hz, 30% band share, motion 100 mg) are heuristics and may need tuning after the first real recordings.
- SpO2 uses the placeholder `110 - 25R` and is UNCALIBRATED. No reference oximeter has been used.
- OLED (Part G): compiled by the agent with arduino-cli (it builds), but the real screen, the I2C timing with the OLED on the bus and the BLE write from Windows to the board were NOT tested on hardware. The OLED needs the PC running `server.py`.
- Next steps in `AGENT_PLAN.md`: Phase 6 (reconnect to the teammates' app) is optional.

