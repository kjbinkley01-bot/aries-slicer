# Aries Slice

A fast slicer for the **Voxelab Aries** that runs in your browser, plus **Aries Link**, a small helper that sends prints to the Aries over Wi-Fi.

- Open an STL, pick material, quality, infill, walls, supports and bed adhesion, and get G-code in about a second.
- 3D layer-by-layer preview with a time breakdown per feature (walls, skin, infill, travel).
- G-code tuned for the Aries: bed-centre origin (−100 to 100 mm), 200 mm cube, 0.4 mm nozzle, 1.75 mm filament.
- With Aries Link running: find the printer, send and print, upload only, pause, resume, cancel, and live temperatures and progress.

## Printing over Wi-Fi (Windows)

Browsers can't open the raw network connection the Aries uses (TCP port 8899), so Aries Link runs on your PC and passes prints along.

1. Install [Python 3](https://www.python.org/downloads/) and tick "Add python.exe to PATH".
2. Download this repo (Code → Download ZIP) and unzip it.
3. Double-click **Start Aries Link.bat**. Your browser opens the slicer at `http://localhost:8642`.
4. In **Print over Wi-Fi**, click **Find** or type the IP address from the Aries' Info screen.

Use **Start Aries Link (phones too).bat** to open the slicer from a phone or tablet on the same Wi-Fi. Close VoxelMaker first: the Aries accepts one connection at a time.

Aries Link only uses the Python standard library. It listens on 127.0.0.1 unless started with `--lan`, accepts API calls only from the page it serves, and only connects to private network addresses.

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
| `~M119` | Machine state, endstops, current file |
| `~M27` | Progress (bytes and layer) |
| `~M28 <size> 0:/user/<name>` | Start an upload |
| `~M29` | Finish the upload |
| `~M23 0:/user/<name>` | Start printing a file |
| `~M24` / `~M25` / `~M26` | Resume / pause / cancel |

After `~M28`, the file goes in 4112-byte packets: a 16-byte big-endian header (`0x5A5AA5A5`, packet number from 0, data length up to 4096, CRC-32 of the data) followed by the data zero-padded to 4096 bytes.

## Tests

```sh
node tests/slice.test.js      # slices several shapes and checks the G-code
tests/run-e2e.sh              # fake Aries + Aries Link + browser test (needs Playwright)
```

`tests/fake_aries.py` is a stand-in printer that speaks the same protocol and rejects malformed uploads. The real printer hasn't been through these tests, so try **Upload only** or a small print first.
