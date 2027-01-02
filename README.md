# Aries Slice

A fast slicer for the **Voxelab Aries** that runs in your browser, plus **Aries Link**, a small helper that sends prints to the Aries over Wi-Fi.

- Open an STL, pick material, quality, infill, walls, supports and bed adhesion, and get G-code in about a second.
- 3D layer-by-layer preview with a time breakdown per feature (walls, skin, infill, travel).
- G-code tuned for the Aries: bed-centre origin (−100 to 100 mm), 200 mm cube, 0.4 mm nozzle, 1.75 mm filament.
- With Aries Link running: find the printer, send and print, upload only, pause, resume, cancel, and live temperatures and progress.
- **Printer diagnostics** (the Printer button): live monitoring matched to the layer and feature being printed, health tests, leveling help, print history and upkeep reminders.

## Printing over Wi-Fi (Windows)

Browsers can't open the raw network connection the Aries uses (TCP port 8899), so Aries Link runs on your PC and passes prints along.

1. Install [Python 3](https://www.python.org/downloads/) and tick "Add python.exe to PATH".
2. Download this repo (Code → Download ZIP) and unzip it.
3. Double-click **Start Aries Link.bat**. Your browser opens the slicer at `http://localhost:8642`.
4. In **Print over Wi-Fi**, click **Find** or type the IP address from the Aries' Info screen.

Use **Start Aries Link (phones too).bat** to open the slicer from a phone or tablet on the same Wi-Fi. Close VoxelMaker first: the Aries accepts one connection at a time.

Aries Link only uses the Python standard library. It listens on 127.0.0.1 unless started with `--lan`, accepts API calls only from the page it serves, and only connects to private network addresses.

## Printer diagnostics

Aries Link samples the printer every few seconds while the page is open or a print is running. Because it indexed the file it sent, every reading can be matched to the layer, feature (wall, infill, skin…), fan setting and plastic flow at that moment.

| Tab | What it does |
| --- | --- |
| **Live** | Progress, layer, time left (corrected by your printer's real speed once it has finished two prints), temperature charts with the feature and fan underneath, and findings as they appear. The 3D preview follows the print when the file on the printer is the one you sliced. Optional browser notifications when a print finishes, pauses itself or stalls. |
| **Health tests** | Heater, bed and part-fan tests. The first run of each becomes your baseline; later runs are compared with it. |
| **Leveling** | A level-check print (nine squares on a 3 × 3 grid). Rate each square and it tells you which front knob to turn, or whether to change the Z offset (the Aries has two front knobs and a fixed point at the back), and spots a dished or domed plate. The paper-test helper homes the printer and moves the nozzle to each point. |
| **Upkeep** | Filament left on the spool (prints are subtracted automatically; the Wi-Fi panel warns when a print needs more than is left), maintenance reminders by print hours, and how your print times compare with estimates. |
| **History** | Every print Aries Link saw, with its findings, charts and a CSV of the readings. |
| **Info** | Model, firmware, room temperature (from the idle bed) and the raw reply to every information command. |

What the findings look for:

- **The part fan cooling the nozzle**: the nozzle dips mostly while the fan runs. Usually a missing silicone sock or a duct aimed at the block.
- **The hotend at its melt limit**: the nozzle dips during the highest-flow sections (fast infill). Slow those down or print hotter.
- **A loose thermistor**: readings jump 10 °C or more between samples with no change of target. These glitches are kept out of the other rules so they don't look like other problems.
- **Swinging or low bed and nozzle temperatures**, and a bed that never reaches its target.
- **Self-pauses** (usually a filament runout), **stalls** with no progress for two minutes, and **pace** against the estimate.
- Heater tests: slower warm-up than your baseline, overshoot, wobble. Fan test: how far the nozzle drops with the fan at full.

History, logs and baselines live in a `data` folder next to `aries_link.py`.

What it can't see: layer shifts, warping, stringing or spaghetti. Those need a camera.

## Files

| File | What it is |
| --- | --- |
| `index.html` | The slicer page (UI, 3D preview, Wi-Fi panel) |
| `slicer.js` | Slicing engine and G-code writer (works in the browser and in Node) |
| `worker.js` | Runs the slicer off the main thread |
| `clipper.js` | [Clipper](http://www.angusj.com/clipper2/) 6.4.2 polygon library, Boost Software License |
| `aries_link.py` | The Wi-Fi helper: web server plus the Aries network protocol |
| `Start Aries Link*.bat` | Windows launchers |
| `tests/` | Slicer smoke test, a fake Aries for testing, and a browser end-to-end test |

## The Aries network protocol

Worked out from the Aries firmware (v1.1.3). Commands are text lines starting with `~`, sent to TCP port 8899.

| Command | Purpose |
| --- | --- |
| `~M601 S1` / `~M602` | Take / release control |
| `~M115` | Machine info |
| `~M105` | Nozzle and bed temperatures |
| `~M119` | Machine state and endstops. Firmware 1.1.3 never names the file. A paused print still says `BUILDING_FROM_SD` with `MoveMode: PAUSED`, and so does a finished one (at 100%) until its message is closed |
| `~M27` | Progress as `byte N/100`: lines run so far as a whole percent of all lines. Lines containing a `;` are skipped and not counted, but are in the total, so it stops short of 100 |
| `~M28 <size> 0:/user/<name>` | Start an upload |
| `~M29` | Finish the upload |
| `~M23 0:/user/<name>` | Start printing a file |
| `~M24` / `~M25` / `~M26` | Resume / pause / cancel |
| `~M114` | Nozzle position, polled for the live view. Reads all zeros until the printer has homed |
| `~M104` / `~M140` / `~M106` / `~M107` | Nozzle and bed targets, part fan (health tests) |
| `~G28` / `~G90` / `~G1` / `~M18` | Home, absolute moves, motors off (leveling helper) |

After `~M28`, the file goes in 4112-byte packets: a 16-byte big-endian header (`0x5A5AA5A5`, packet number from 0, data length up to 4096, CRC-32 of the data) followed by the data zero-padded to 4096 bytes.

## Tests

```sh
node tests/slice.test.js      # slices several shapes and checks the G-code
python3 tests/diag_test.py    # G-code index, finding rules, health-test verdicts, print sessions
tests/run-e2e.sh              # fake Aries + Aries Link + browser test of Wi-Fi printing (needs Playwright)
tests/run-diag-e2e.sh         # browser test of the Printer sheet against a fake Aries running 20x faster
```

`tests/fake_aries.py` is a stand-in printer that speaks the same protocol and rejects malformed uploads. It simulates heaters, the part fan, motion and printing, and can misbehave on purpose: `--fault fan-cools`, `thermistor`, `cold-bed`, `slow-heater`, `runout` or `slow-print`. The real printer hasn't been through these tests, so try **Upload only** or a small print first.
