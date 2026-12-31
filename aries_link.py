#!/usr/bin/env python3
"""Aries Link: send prints from Aries Slice to a Voxelab Aries over Wi-Fi.

Browsers can't open the raw TCP connection the Aries uses, so this small helper
serves Aries Slice at http://localhost:8642 and passes uploads and status
requests on to the printer. Python 3.8+ standard library only.

Usage:
    python aries_link.py                 open the slicer in your browser
    python aries_link.py --printer 192.168.1.50
    python aries_link.py --lan           also allow phones/tablets on your Wi-Fi
    python aries_link.py --port 8642 --no-browser

Printer protocol (FlashForge firmware on the Aries, TCP port 8899), as read
from the Aries 1.1.3 firmware:
    ~M601 S1                     take control        -> "Control Success."
    ~M115 / ~M105 / ~M119 / ~M27 info / temps / status / progress
    ~M28 <bytes> 0:/user/<name>  start an upload, then packets of 4112 bytes:
                                 16-byte big-endian header (0x5A5AA5A5, seq,
                                 data length, CRC-32 of the data) + 4096 data
                                 bytes, zero padded
    ~M29                         finish the upload
    ~M23 0:/user/<name>          start printing that file
    ~M24 / ~M25 / ~M26           resume / pause / cancel
    ~M602                        release control
    ~M114                        head position
    ~M104 / ~M140 / ~M106 / ~M107  heater targets and part fan (used by the health tests)
    ~G28 / ~G90 / ~G1 / ~M18     home, absolute moves, motors off (used by the leveling helper)

Diagnostics: while the page is open or a print is running, a monitor samples
temperatures, state and progress every few seconds. Prints sent from Aries
Slice are indexed (byte offset -> layer, feature, fan, flow), so every sample
can be matched to what the printer was doing at that moment. History, logs and
test baselines are kept in a "data" folder next to this script.
"""
import argparse
import bisect
import collections
import ipaddress
import json
import os
import re
import select
import socket
import statistics
import struct
import sys
import threading
import time
import uuid
import webbrowser
import zlib
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

VERSION = "1.3.1"
PRINTER_PORT = 8899
CHUNK = 4096
MAGIC = 0x5A5AA5A5
HERE = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = os.path.join(HERE, "web") if os.path.isdir(os.path.join(HERE, "web")) else HERE
WEB_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/index.html": ("index.html", "text/html; charset=utf-8"),
    "/slicer.js": ("slicer.js", "text/javascript; charset=utf-8"),
    "/worker.js": ("worker.js", "text/javascript; charset=utf-8"),
    "/clipper.js": ("clipper.js", "text/javascript; charset=utf-8"),
}
MAX_UPLOAD = 512 * 1024 * 1024
DATA_DIR = os.environ.get("ARIES_LINK_DATA") or os.path.join(HERE, "data")
FILAMENT_AREA = 3.14159265 * (1.75 / 2) ** 2
TIME_SCALE = float(os.environ.get("ARIES_LINK_TIME_SCALE") or 1)  # tests only: shortens health-test waits


class PrinterError(Exception):
    pass


class Printer:
    """One TCP session with the Aries. Use as a context manager: takes control on enter, releases on exit."""

    def __init__(self, ip, timeout=6.0):
        self.ip = ip
        self.timeout = timeout
        self.sock = None
        self.log = []

    def __enter__(self):
        try:
            self.sock = socket.create_connection((self.ip, PRINTER_PORT), timeout=self.timeout)
        except OSError as e:
            raise PrinterError(f"Could not reach the printer at {self.ip}:{PRINTER_PORT} ({e}). Check the IP on the printer's Info screen and that it is on the same Wi-Fi.")
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        reply = self.cmd("~M601 S1")
        if "Control failed" in reply:
            self.close()
            raise PrinterError("The printer refused control. VoxelMaker or another computer may be connected; close it and try again.")
        return self

    def __exit__(self, *exc):
        try:
            if self.sock:
                self.sock.sendall(b"~M602\r\n")
                self._read_until_ok(2.0)
        except OSError:
            pass
        self.close()

    def close(self):
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
            self.sock = None

    def _read_until_ok(self, timeout):
        buf = b""
        end = time.time() + timeout
        while time.time() < end:
            r, _, _ = select.select([self.sock], [], [], max(0.05, end - time.time()))
            if not r:
                break
            chunk = self.sock.recv(4096)
            if not chunk:
                break
            buf += chunk
            if re.search(rb"(^|\n)ok\.?\s*$", buf) or b"failed" in buf.lower():
                break
        return buf.decode("utf-8", "replace")

    def cmd(self, line, timeout=None):
        self.sock.sendall(line.encode("ascii") + b"\r\n")
        reply = self._read_until_ok(timeout or self.timeout)
        self.log.append((line, reply))
        return reply

    def drain(self):
        """Read whatever the printer has sent without waiting."""
        out = b""
        while True:
            r, _, _ = select.select([self.sock], [], [], 0)
            if not r:
                break
            chunk = self.sock.recv(4096)
            if not chunk:
                raise PrinterError("The printer closed the connection during the upload.")
            out += chunk
        return out.decode("utf-8", "replace")

    def status(self):
        info = self.cmd("~M115")
        temps = self.cmd("~M105")
        state = self.cmd("~M119")
        prog = self.cmd("~M27")
        out = parse_status(info, temps, state, prog)
        out["state"] = sample_from(temps, state, prog)["s"]
        return out

    def temps(self):
        return parse_temps(self.cmd("~M105"))

    def state(self):
        return sample_from(self.cmd("~M105"), self.cmd("~M119"), self.cmd("~M27"))["s"]

    def upload(self, name, data, on_progress=None):
        reply = self.cmd(f"~M28 {len(data)} 0:/user/{name}", timeout=10)
        if "out of space" in reply.lower():
            raise PrinterError("The printer is out of storage space. Delete old files on the printer and try again.")
        if "ok" not in reply.lower():
            raise PrinterError("The printer did not accept the upload: " + reply.strip()[:200])
        seq = 0
        sent = 0
        last_report = 0.0
        while sent < len(data):
            piece = data[sent:sent + CHUNK]
            header = struct.pack(">IIII", MAGIC, seq, len(piece), zlib.crc32(piece) & 0xFFFFFFFF)
            self.sock.sendall(header + piece.ljust(CHUNK, b"\0"))
            sent += len(piece)
            seq += 1
            back = self.drain()
            if back and re.search(r"error|fail|abort", back, re.I):
                raise PrinterError("The printer reported a transfer error: " + back.strip()[:200])
            now = time.time()
            if on_progress and (now - last_report > 0.25 or sent >= len(data)):
                last_report = now
                on_progress(sent, len(data))
        reply = self.cmd("~M29", timeout=30)
        if re.search(r"error|fail", reply, re.I):
            raise PrinterError("The printer did not save the file: " + reply.strip()[:200])
        return reply

    def start(self, name):
        reply = self.cmd(f"~M23 0:/user/{name}", timeout=15)
        if re.search(r"fail|error", reply, re.I):
            raise PrinterError("The printer could not start the file: " + reply.strip()[:200])
        return reply


def parse_status(info, temps, state, prog):
    def find(pat, text, cast=str):
        m = re.search(pat, text)
        return cast(m.group(1).strip()) if m else None

    out = {
        "machine": find(r"Machine Type:\s*([^\r\n]+)", info),
        "name": find(r"Machine Name:[ \t]*([^\r\n]*)", info),
        "firmware": find(r"Firmware:\s*([^\r\n]+)", info),
        "nozzle": find(r"T0:\s*(-?\d+(?:\.\d+)?)", temps, float),
        "nozzleTarget": find(r"T0:\s*-?\d+(?:\.\d+)?\s*/\s*(-?\d+(?:\.\d+)?)", temps, float),
        "bed": find(r"B:\s*(-?\d+(?:\.\d+)?)", temps, float),
        "bedTarget": find(r"B:\s*-?\d+(?:\.\d+)?\s*/\s*(-?\d+(?:\.\d+)?)", temps, float),
        "state": find(r"MachineStatus:\s*([A-Z_]+)", state),
        "move": find(r"MoveMode:\s*([A-Z_]+)", state),
        "file": find(r"CurrentFile:[ \t]*([^\r\n]*)", state),
        "raw": {"M115": info.strip(), "M105": temps.strip(), "M119": state.strip(), "M27": prog.strip()},
    }
    m = re.search(r"byte\s+(\d+)\s*/\s*(\d+)", prog)
    if m and int(m.group(2)) > 0:
        out["done"] = int(m.group(1))
        out["total"] = int(m.group(2))
        out["percent"] = round(100.0 * int(m.group(1)) / int(m.group(2)), 1)
    m = re.search(r"Layer:\s*(\d+)\s*/\s*(\d+)", prog)
    if m:
        out["layer"], out["layers"] = int(m.group(1)), int(m.group(2))
    return out


def parse_temps(text):
    def num(pat):
        m = re.search(pat, text)
        return float(m.group(1)) if m else None
    return {
        "n": num(r"T0:\s*(-?\d+(?:\.\d+)?)"), "nt": num(r"T0:\s*-?\d+(?:\.\d+)?\s*/\s*(-?\d+(?:\.\d+)?)"),
        "b": num(r"B:\s*(-?\d+(?:\.\d+)?)"), "bt": num(r"B:\s*-?\d+(?:\.\d+)?\s*/\s*(-?\d+(?:\.\d+)?)"),
    }


def safe_name(name):
    base = re.sub(r"\.(gcode|gx|g)$", "", name or "print", flags=re.I)
    base = re.sub(r"[^A-Za-z0-9_.-]+", "_", base).strip("._") or "print"
    return base[:60] + ".gcode"


def check_ip(ip):
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        raise PrinterError("That is not an IP address. Use the number on the printer's Info screen, like 192.168.1.50.")
    if not (addr.is_private or addr.is_loopback):
        raise PrinterError("Only printers on your own network are allowed (an address like 192.168.x.x or 10.x.x.x).")
    return str(addr)


def local_ips():
    ips = set()
    for target in ("10.255.255.255", "192.168.255.255", "172.31.255.255"):
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect((target, 1))  # no packet is sent; this just picks the outgoing interface
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                ips.add(ip)
        except OSError:
            pass
        finally:
            s.close()
    return sorted(ips)


def probe(ip):
    try:
        with socket.create_connection((ip, PRINTER_PORT), timeout=0.6) as s:
            s.settimeout(1.5)
            s.sendall(b"~M601 S1\r\n")
            time.sleep(0.15)
            s.sendall(b"~M115\r\n")
            buf = b""
            end = time.time() + 1.5
            while time.time() < end and b"Machine Type" not in buf:
                try:
                    chunk = s.recv(4096)
                except socket.timeout:
                    break
                if not chunk:
                    break
                buf += chunk
            try:
                s.sendall(b"~M602\r\n")
            except OSError:
                pass
            text = buf.decode("utf-8", "replace")
            m = re.search(r"Machine Type:\s*([^\r\n]+)", text)
            n = re.search(r"Machine Name:[ \t]*([^\r\n]*)", text)
            return {"ip": ip, "machine": m.group(1).strip() if m else "Unknown printer", "name": n.group(1).strip() if n else ""}
    except OSError:
        return None


def scan():
    found = []
    nets = []
    for ip in local_ips():
        try:
            nets.append(ipaddress.ip_network(ip + "/24", strict=False))
        except ValueError:
            pass
    hosts = [str(h) for net in nets for h in net.hosts()][:1024]
    with ThreadPoolExecutor(max_workers=64) as ex:
        for res in ex.map(probe, hosts):
            if res:
                found.append(res)
    return {"networks": [str(n) for n in nets], "printers": found}


JOBS = {}
JOBS_LOCK = threading.Lock()
def fmt_span(sec):
    sec = int(round(sec))
    return f"{sec} s" if sec < 90 else f"{sec // 60} min"


class PrinterLock:
    """One user of the printer at a time.

    During a print the monitor keeps its connection open between readings, the way VoxelMaker does, instead of
    joining and leaving the printer's Wi-Fi module every two seconds. The printer gives control to one connection
    at a time, so anyone else who takes the lock closes the kept connection first."""

    def __init__(self):
        self._lock = threading.Lock()
        self.kept = None

    def acquire(self, blocking=True, timeout=-1, keep=False):
        ok = self._lock.acquire(blocking, timeout)
        if ok and not keep:
            self.drop()
        return ok

    def drop(self):
        p, self.kept = self.kept, None
        if p:
            p.__exit__()

    def release(self):
        self._lock.release()

    def __enter__(self):
        self.acquire()

    def __exit__(self, *exc):
        self.release()


PRINTER_LOCK = PrinterLock()


# ---------------------------------------------------------------------------
# Storage: small JSON files in DATA_DIR (history, upkeep, test baselines, G-code indexes, print logs)
# ---------------------------------------------------------------------------
STORE_LOCK = threading.Lock()


def data_path(*parts):
    path = os.path.join(DATA_DIR, *parts)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return path


def load_json(name, default):
    try:
        with open(data_path(name), "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save_json(name, obj):
    path = data_path(name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f)
    os.replace(tmp, path)


# ---------------------------------------------------------------------------
# G-code index: byte offset -> layer, feature, fan, flow, estimated time
# ---------------------------------------------------------------------------
TYPE_CODES = ["WALL-OUTER", "WALL-INNER", "SKIN", "FILL", "SUPPORT", "SUPPORT-INTERFACE", "SKIRT"]
TYPE_LABELS = ["outer wall", "inner wall", "top/bottom", "infill", "support", "support roof", "skirt/brim/raft", "travel", "start/end", "mixed features"]
MIXED = 9
MOVE_RE = re.compile(rb"([XYZEF])(-?\d+(?:\.\d+)?)")
INDEXES = {}


def gcode_index(data, name=""):
    """Read G-code once and record where each layer and feature starts, so progress bytes can be explained."""
    layers = []      # [byte, layer, z, est_seconds_at_end]
    segs = []        # [byte, layer, type, fan(0-1), flow mm3/s]
    header = {}
    layer, z, typ, fan = -1, 0.0, 8, 0.0
    x = y = 0.0
    e = 0.0
    feed = 1500.0
    seg_vol = seg_time = 0.0
    off = 0
    relative_e = False
    rows = data.split(b"\n")
    if rows and not rows[-1]:
        rows.pop()  # a final newline doesn't start another line
    marks = [0] * 101  # byte where each whole percent of the file's lines begins; the Aries counts lines
    pct = count = 0

    def close_seg():
        if segs and seg_time > 0:
            segs[-1][4] = round(seg_vol / seg_time, 2)

    def open_seg(at):
        nonlocal seg_vol, seg_time
        close_seg()
        seg_vol = seg_time = 0.0
        segs.append([at, layer, typ, fan, 0.0])

    open_seg(0)
    for raw in rows:
        line = raw.strip()
        start = off
        off += len(raw) + 1
        # the Aries skips lines with a ; without counting them, but does include them in the total
        count += b";" not in raw
        while pct < 100 and count * 100 >= (pct + 1) * len(rows):
            pct += 1
            marks[pct] = start
        if not line:
            continue
        c = line[:1]
        if c == b";":
            if line.startswith(b";LAYER:"):
                try:
                    layer = int(line[7:])
                except ValueError:
                    continue
                typ = 8
                layers.append([start, layer, z, None])
                open_seg(start)
            elif line.startswith(b";Z:") and layers:
                try:
                    z = float(line[3:])
                    layers[-1][2] = z
                except ValueError:
                    pass
            elif line.startswith(b";TYPE:"):
                code = line[6:].decode("ascii", "replace")
                typ = TYPE_CODES.index(code) if code in TYPE_CODES else 8
                open_seg(start)
            elif line.startswith(b";TIME_ELAPSED:") and layers:
                try:
                    layers[-1][3] = float(line[14:])
                except ValueError:
                    pass
            elif line.startswith(b";TIME:"):
                header["est_seconds"] = float(line[6:] or 0)
            elif line.startswith(b";Filament weight:"):
                m = re.search(rb"([\d.]+)", line)
                header["grams"] = float(m.group(1)) if m else None
            elif line.startswith(b";Filament used:"):
                m = re.search(rb"([\d.]+)", line)
                header["filament_m"] = float(m.group(1)) if m else None
            continue
        if c == b"M":
            if line.startswith(b"M106"):
                m = re.search(rb"S(\d+)", line)
                fan = round(int(m.group(1)) / 255, 2) if m else 1.0
                open_seg(start)
            elif line.startswith(b"M107"):
                fan = 0.0
                open_seg(start)
            elif line.startswith(b"M83"):
                relative_e = True
            elif line.startswith(b"M82"):
                relative_e = False
            continue
        if c == b"G" and (line.startswith(b"G1 ") or line.startswith(b"G0 ")):
            nx, ny, ne = x, y, None
            for k, v in MOVE_RE.findall(line.split(b";")[0]):
                if k == b"X":
                    nx = float(v)
                elif k == b"Y":
                    ny = float(v)
                elif k == b"E":
                    ne = float(v)
                elif k == b"F":
                    feed = float(v) or feed
            d = ((nx - x) ** 2 + (ny - y) ** 2) ** 0.5
            if ne is not None:
                de = ne if relative_e else ne - e
                if de > 0 and d > 0:
                    seg_vol += de * FILAMENT_AREA
                    seg_time += d / (feed / 60.0)
                if not relative_e:
                    e = ne
            x, y = nx, ny
        elif line.startswith(b"G92"):
            m = re.search(rb"E(-?[\d.]+)", line)
            if m:
                e = float(m.group(1))
    close_seg()
    # fill missing layer times by spreading the total evenly
    total = header.get("est_seconds") or 0
    for i, L in enumerate(layers):
        if L[3] is None:
            L[3] = total * (i + 1) / max(1, len(layers))
    segs = [s for i, s in enumerate(segs) if i + 1 >= len(segs) or segs[i + 1][0] > s[0]]
    marks[pct + 1:] = [len(data)] * (100 - pct)
    marks[100] = len(data)
    return {"name": name, "size": len(data), "layers": layers, "segs": segs, "marks": marks, "last": pct,
            "est_seconds": total, "grams": header.get("grams"), "filament_m": header.get("filament_m")}


def remember_index(name, data):
    try:
        idx = gcode_index(data, name)
    except Exception as e:  # an index is a nice-to-have; never block a print on it
        sys.stderr.write(f"  could not index {name}: {e}\n")
        return None
    INDEXES[name] = idx
    try:
        save_json(os.path.join("index", name + ".json"), idx)
    except OSError:
        pass
    return idx


def find_index(name, size=None):
    if not name:
        return None
    idx = INDEXES.get(name) or load_json(os.path.join("index", safe_name(name) + ".json"), None)
    if idx:
        INDEXES[name] = idx
    return idx


def where_in(idx, byte):
    """Layer, feature, fan, flow and estimated elapsed seconds at a byte offset."""
    if not idx or byte is None:
        return {}
    segs, layers = idx["segs"], idx["layers"]
    i = bisect.bisect_right([s[0] for s in segs], byte) - 1 if segs else -1
    out = {}
    if i >= 0:
        sg = segs[i]
        out.update(ly=sg[1], ty=sg[2], fan=sg[3], fl=sg[4])
    if layers:
        j = bisect.bisect_right([L[0] for L in layers], byte) - 1
        if j >= 0:
            t0 = layers[j - 1][3] if j > 0 else 0
            b0, b1 = layers[j][0], layers[j + 1][0] if j + 1 < len(layers) else idx["size"]
            frac = (byte - b0) / max(1, b1 - b0)
            out["est"] = round(t0 + (layers[j][3] - t0) * min(1, max(0, frac)), 1)
            out["z"] = layers[j][2]
            out["ln"] = len(layers)
    return out


def percent_span(idx, pc):
    """The stretch of the file covered by one whole percent, as (first byte, end byte, estimated seconds)."""
    pc = max(0, min(99, int(pc)))
    b0, b1 = idx["marks"][pc], idx["marks"][pc + 1]
    t0, t1 = where_in(idx, b0).get("est") or 0, where_in(idx, b1).get("est") or 0
    return b0, b1, max(0.0, t1 - t0)


def where_near(idx, pc, active, height=None):
    """Like where_in, for a printer that only reports whole percents.

    `active` is how long it has been printing since the percent last changed. The position inside the percent is
    estimated from that. Features change many times within one percent, so flow is averaged over it, and the
    feature is only named when it makes up most of it.
    """
    b0, b1, secs = percent_span(idx, pc)
    byte = idx["size"] if pc >= 100 else int(b0 + (b1 - b0) * min(0.99, active / secs if secs > 0 else 0))
    out = where_in(idx, byte)
    segs = idx["segs"]
    i = max(0, bisect.bisect_right([s[0] for s in segs], b0) - 1)
    share, flow, weight = collections.Counter(), 0.0, 0
    while i < len(segs) and segs[i][0] < b1:
        end = segs[i + 1][0] if i + 1 < len(segs) else idx["size"]
        n = max(0, min(b1, end) - max(b0, segs[i][0]))
        share[segs[i][2]] += n
        if segs[i][4] > 0:
            flow, weight = flow + segs[i][4] * n, weight + n
        i += 1
    if share:
        top, n = share.most_common(1)[0]
        out["ty"] = top if n >= 0.7 * sum(share.values()) else MIXED
    out["fl"] = round(flow / weight, 2) if weight else 0.0
    out.update(d=byte, T=idx["size"], ap=1)
    if height is not None and pc < 100:
        # The nozzle height gives the exact layer. Only trust it when that layer is where the percentage says.
        lo, hi = idx["marks"][max(0, pc - 1)], idx["marks"][min(100, pc + 2)]
        for i, L in enumerate(idx["layers"]):
            end = idx["layers"][i + 1][0] if i + 1 < len(idx["layers"]) else idx["size"]
            if abs(L[2] - height) < 0.03 and L[0] <= hi and end >= lo:
                out.update(ly=L[1], z=L[2], ln=len(idx["layers"]), ap=0)
                break
    return out


# ---------------------------------------------------------------------------
# Analysis: turn samples from one print into findings people can act on
# ---------------------------------------------------------------------------
def _steady(samples, key, target_key, tol):
    """Samples taken after the heater first reached its target, while the target stayed the same."""
    out, reached, last_target = [], False, None
    for s in samples:
        tv, tg = s.get(key), s.get(target_key)
        if tv is None or not tg:
            reached, last_target = False, tg
            continue
        if tg != last_target:
            reached, last_target = False, tg
        if not reached and tv >= tg - tol:
            reached = True
        if reached:
            out.append(s)
    return out


def _still_warming(heated):
    """True while the bed is on its way to its target. A slow climb is normal; only a plateau below target isn't."""
    last = heated[-1]
    if last["b"] >= last["bt"] - 2:
        return True  # it has arrived
    window = [s for s in heated if s["t"] >= last["t"] - 180]
    if window[-1]["t"] - window[0]["t"] < 170:
        return True  # too early to tell
    third = max(1, len(window) // 3)  # averages, because the Aries reports whole degrees
    return statistics.mean(s["b"] for s in window[-third:]) - statistics.mean(s["b"] for s in window[:third]) >= 1.0


def finding(level, kind, title, detail, **evidence):
    return {"level": level, "kind": kind, "title": title, "detail": detail, "evidence": evidence}


def analyze(samples, idx=None, events=()):
    """Rules over one print's samples. Levels: ok, info, warn, bad."""
    out = []
    metrics = {}
    printing = [s for s in samples if s.get("s") in ("BUILDING_FROM_SD", "PAUSED")]
    if len(printing) < 5:
        return {"findings": out, "metrics": metrics}

    # Nozzle: how far below target, and when
    noz = [s for s in _steady(printing, "n", "nt", 2) if s.get("s") == "BUILDING_FROM_SD"]
    # Readings that jump 10 °C or more between samples with no change of target. Real temperatures can't move that
    # fast, so these are sensor glitches (a loose thermistor): count them, then leave them out of the other rules.
    jumps, glitch = 0, set()
    for i in range(1, len(noz)):
        a, b = noz[i - 1], noz[i]
        if a.get("nt") == b.get("nt") and b["t"] - a["t"] <= 4 and abs(b["n"] - a["n"]) >= 10:
            jumps += 1
            glitch.add(i if abs(b["n"] - b["nt"]) > abs(a["n"] - a["nt"]) else i - 1)
    noz = [s for i, s in enumerate(noz) if i not in glitch]
    if len(noz) >= 10:
        errs = [s["n"] - s["nt"] for s in noz]
        sd = statistics.pstdev(errs)
        metrics["nozzle_sd"] = round(sd, 2)
        metrics["nozzle_min_err"] = round(min(errs), 1)
        sag = [s for s in noz if s["n"] < s["nt"] - 4]
        share = len(sag) / len(noz)
        metrics["nozzle_sag_share"] = round(share, 3)
        if sag and share >= 0.03:
            by_type = collections.Counter(s.get("ty", 8) for s in sag)
            all_type = collections.Counter(s.get("ty", 8) for s in noz)
            worst_t, _ = max(by_type.items(), key=lambda kv: kv[1] / max(1, all_type[kv[0]]))
            fan_on = [s for s in noz if (s.get("fan") or 0) > 0]
            fan_off = [s for s in noz if not (s.get("fan") or 0)]
            sag_on = sum(1 for s in fan_on if s["n"] < s["nt"] - 4) / max(1, len(fan_on))
            sag_off = sum(1 for s in fan_off if s["n"] < s["nt"] - 4) / max(1, len(fan_off))
            flows = sorted(s.get("fl") or 0 for s in noz)
            p75 = flows[int(len(flows) * 0.75)] if flows else 0
            sag_flow = statistics.mean([s.get("fl") or 0 for s in sag])
            worst = min(s["n"] - s["nt"] for s in sag)
            if len(fan_on) >= 5 and len(fan_off) >= 5 and sag_on > 2 * sag_off + 0.05:
                out.append(finding("warn", "cooling", "The part fan is cooling the nozzle",
                                   f"The nozzle dropped up to {abs(worst):.0f} °C below target, mostly while the part fan was on "
                                   f"({sag_on:.0%} of fan-on time vs {sag_off:.0%} with it off). Check the silicone sock on the heater block "
                                   "and that the fan duct points at the part, not the nozzle. The Fan test can confirm it.",
                                   fan_on_share=round(sag_on, 3), fan_off_share=round(sag_off, 3), worst=round(worst, 1)))
            elif p75 > 0 and sag_flow >= p75:
                out.append(finding("warn", "melt", f"The hotend can't keep up during {TYPE_LABELS[worst_t]}",
                                   f"The nozzle fell up to {abs(worst):.0f} °C below target while pushing about {sag_flow:.1f} mm³/s. "
                                   "That can under-extrude. Lower the infill or wall speed, or raise the nozzle temperature 5-10 °C.",
                                   flow=round(sag_flow, 1), worst=round(worst, 1), feature=TYPE_LABELS[worst_t]))
            else:
                out.append(finding("warn", "nozzle_low", "The nozzle ran below its target",
                                   f"{share:.0%} of the print was more than 4 °C under target (worst {abs(worst):.0f} °C), "
                                   f"most often during {TYPE_LABELS[worst_t]}. Run the Heater test to see if the heater is weakening.",
                                   share=round(share, 3), worst=round(worst, 1)))
        if sd > 2.5:
            out.append(finding("warn", "nozzle_swing", "Nozzle temperature is swinging",
                               f"It varied ±{sd:.1f} °C around the target. Steady is under ±1.5 °C. Swings show up as banding; "
                               "check the thermistor is seated and the heater block isn't in a draft.", sd=round(sd, 2)))
        metrics["nozzle_jumps"] = jumps
        if jumps:
            out.append(finding("bad", "thermistor", "Nozzle reading jumped suddenly",
                               f"The nozzle temperature jumped 10 °C or more between readings {jumps} time(s) with no change in target. "
                               "Real temperatures can't move that fast; this usually means a loose thermistor or a damaged wire. "
                               "Check it before long prints.", jumps=jumps))
        if not any(f["kind"] in ("cooling", "melt", "nozzle_low", "nozzle_swing", "thermistor") for f in out):
            out.append(finding("ok", "nozzle_ok", "Nozzle temperature steady", f"Held within ±{max(0.5, sd):.1f} °C of target.", sd=round(sd, 2)))

    # Bed
    bed = [s for s in _steady(printing, "b", "bt", 2) if s.get("s") == "BUILDING_FROM_SD"]
    heated = [s for s in printing if (s.get("bt") or 0) > 0 and s.get("b") is not None]
    if len(heated) >= 20 and len(bed) < 0.1 * len(heated) and not _still_warming(heated):
        peak = max(s["b"] for s in heated)
        out.append(finding("bad", "bed_never", "The bed never reached its target",
                           f"It peaked at {peak:.0f} °C against {heated[-1]['bt']:.0f} °C. Expect poor sticking and warping. "
                           "Check the room isn't cold or drafty, and run the Bed test.", peak=round(peak, 1)))
    elif len(bed) >= 10:
        errs = [s["b"] - s["bt"] for s in bed]
        sd = statistics.pstdev(errs)
        low = sum(1 for v in errs if v < -3) / len(errs)
        metrics["bed_sd"], metrics["bed_low_share"] = round(sd, 2), round(low, 3)
        if low > 0.1:
            out.append(finding("warn", "bed_low", "The bed couldn't hold its temperature",
                               f"It was more than 3 °C under target for {low:.0%} of the print. A cold room or a draft is the usual cause; "
                               "an enclosure or a cardboard box around the printer helps.", share=round(low, 3)))
        elif sd > 1.5:
            out.append(finding("warn", "bed_swing", "Bed temperature is swinging", f"It varied ±{sd:.1f} °C around the target.", sd=round(sd, 2)))
        else:
            out.append(finding("ok", "bed_ok", "Bed temperature steady", f"Held within ±{max(0.5, sd):.1f} °C of target.", sd=round(sd, 2)))

    # Pace: actual time against the slicer's estimate at the same byte
    run = [s for s in printing if s.get("est") is not None]
    if idx and len(run) >= 10 and run[-1].get("d"):
        t_start = printing[0]["t"]
        paused = 0.0
        for a, b in zip(printing, printing[1:]):
            if a.get("s") == "PAUSED":
                paused += b["t"] - a["t"]
        actual = run[-1]["t"] - t_start - paused
        est = run[-1]["est"]
        progress = run[-1]["d"] / max(1, run[-1].get("T") or idx["size"])
        if est > 60 and progress > 0.05:
            ratio = actual / est
            metrics["pace"] = round(ratio, 3)
            if ratio > 1.2:
                out.append(finding("info", "pace", f"Running {ratio - 1:.0%} slower than estimated",
                                   "The Aries is taking longer than the slicer predicted. Aries Slice uses your finished prints to correct its estimates.",
                                   ratio=round(ratio, 3)))
            elif ratio < 0.8:
                out.append(finding("info", "pace", f"Running {1 - ratio:.0%} faster than estimated", "Estimates will adjust after a few prints.", ratio=round(ratio, 3)))

    for ev in events:
        if ev.get("kind") == "self_pause":
            out.append(finding("warn", "self_pause", "The printer paused by itself",
                               "Nobody pressed pause from Aries Slice. The Aries pauses itself when its filament sensor runs out; check the spool and the filament path.",
                               at=ev.get("t")))
        elif ev.get("kind") in ("head_still", "air"):
            out.append(finding("warn", ev["kind"], "The nozzle stopped moving" if ev["kind"] == "head_still" else "The print started above the bed",
                               ev.get("msg", ""), at=ev.get("t")))
        elif ev.get("kind") == "stall":
            out.append(finding("warn", "stall", "Progress stopped for a while", ev.get("msg", ""), at=ev.get("t")))
    order = {"bad": 0, "warn": 1, "info": 2, "ok": 3}
    out.sort(key=lambda f: order.get(f["level"], 9))
    return {"findings": out, "metrics": metrics}


# ---------------------------------------------------------------------------
# Monitor: samples the printer in the background and keeps print history
# ---------------------------------------------------------------------------
ACTIVE = ("BUILDING_FROM_SD", "PAUSED")


class Monitor:
    def __init__(self, ip, start=True):
        self.ip = ip
        self.samples = collections.deque(maxlen=21600)
        self.events = collections.deque(maxlen=300)
        self.lock = threading.Lock()
        self.interest = time.time()
        self.status = None
        self.error = ""
        self.misses = 0
        self.lost_at = 0
        self.info = None
        self.session = None
        self.ambient = None
        self.commanded_pause = 0.0
        self.homed = False
        self.started = None  # (file, time) of the last print this helper started: the Aries doesn't report names
        self.last_poll = 0.0
        self.thread = threading.Thread(target=self.loop, daemon=True)
        if start:
            self.thread.start()

    # --- sampling ---
    def wanted(self):
        return time.time() - self.interest < 120 or self.session is not None

    def interval(self):
        s = self.status or {}
        if self.session or (s.get("nt") or 0) > 0 or (s.get("bt") or 0) > 0:
            return 2.0
        return 5.0

    def loop(self):
        while True:
            time.sleep(0.25)
            if not self.wanted() and PRINTER_LOCK.kept and PRINTER_LOCK.acquire(blocking=False):
                PRINTER_LOCK.release()  # nobody is watching: let go of the printer
            if not self.wanted() or time.time() - self.last_poll < self.interval():
                continue
            self.last_poll = time.time()
            if not PRINTER_LOCK.acquire(blocking=False, keep=True):
                continue  # a job or test holds the printer and records its own samples
            try:
                self.record(sample_from(*self.read()))
                if self.error:
                    gone = time.time() - self.lost_at
                    self.event("back", "ok", f"The printer answered again after {fmt_span(gone)}.")
                self.error, self.misses = "", 0
            except (PrinterError, OSError) as e:
                self.misses += 1
                if self.misses == 1:
                    self.lost_at = time.time()
                if self.misses >= 3 and not self.error:  # one missed reading is normal on this printer's Wi-Fi
                    self.event("unreachable", "warn", str(e))
                    self.error = str(e)
            finally:
                PRINTER_LOCK.release()

    def read(self):
        """One round of readings. While printing or heating the connection stays open for the next round."""
        hold = self.interval() < 5
        for attempt in (0, 1):
            p = PRINTER_LOCK.kept
            if p and p.ip != self.ip:
                PRINTER_LOCK.drop()
                p = None
            reused = p is not None
            if p is None:
                p = Printer(self.ip, timeout=4).__enter__()
            try:
                if self.info is None:
                    self.info = parse_status(p.cmd("~M115"), "", "", "")
                replies = p.cmd("~M105"), p.cmd("~M119"), p.cmd("~M27"), p.cmd("~M114")
                if not all(r.strip() for r in replies):  # cut off part-way: a half reading is worse than none
                    raise PrinterError(f"The printer at {self.ip} stopped answering.")
            except (PrinterError, OSError):
                PRINTER_LOCK.kept = None
                p.close()
                if reused and attempt == 0:
                    continue  # the kept connection went quiet: open a new one straight away
                raise
            if hold:
                PRINTER_LOCK.kept = p
            else:
                PRINTER_LOCK.kept = None
                p.__exit__()
            return replies

    def record(self, s):
        """Store one sample, annotate it from the print's index, and notice changes of state."""
        s.setdefault("t", round(time.time(), 1))
        with self.lock:
            prev = self.status
            idx = self.session and self.session["index"]
            if idx and s.get("s") == "BUILDING_COMPLETED" and s.get("pc", 100) < idx.get("last", 0) - 1:
                s["s"] = "BUILDING_FROM_SD"  # heaters off too early: this is a cancel in progress
            st = s.get("s")
            if st in ACTIVE and (self.session is None or (s.get("f") and s.get("f") != self.session["file"])):
                if self.session:
                    self.finish(prev or s, "cancelled")
                self.start_session(s)
            if self.session:
                self.locate(s, prev)
            self.samples.append(s)
            self.status = s
            if prev and prev.get("s") != st:
                if st == "PAUSED" and time.time() - self.commanded_pause > 20:
                    self.event("self_pause", "warn", "The printer paused by itself. Is the filament out?")
                if st == "BUILDING_COMPLETED":
                    self.event("done", "ok", f"Finished {s.get('f') or 'the print'}.")
            if self.session:
                self.session["log"].append(s)
                self.write_log(s)
                self.watch_position(s, prev)
                if st == "BUILDING_FROM_SD":
                    d = s.get("pc", s.get("d"))
                    self.session["last_frac"] = (s.get("d") or 0) / max(1, s.get("T") or 1)
                    if d != self.session["last_d"]:
                        self.session["last_d"], self.session["last_move"], self.session["stalled"] = d, s["t"], False
                    elif s["t"] - self.session["last_move"] > self.stall_after(s) and not self.session["stalled"]:
                        self.session["stalled"] = True
                        self.event("stall", "warn", f"No progress for {int(s['t'] - self.session['last_move'])} s while printing. The printer may be stuck or waiting.")
                elif st == "PAUSED":
                    self.session["last_move"] = s["t"]
                if st not in ACTIVE:
                    done = st == "BUILDING_COMPLETED" or self.session["last_frac"] >= 0.989
                    self.finish(s, "completed" if done else "cancelled")
            elif st == "READY" and not s.get("nt") and not s.get("bt") and s.get("n") is not None and s.get("b") is not None:
                if s["n"] < 40 and s["b"] < 40 and abs(s["n"] - s["b"]) < 4:
                    self.ambient = round(min(s["n"], s["b"]), 1)
            for key, label in (("n", "nozzle"), ("b", "bed")):
                v = s.get(key)
                if v is not None and (v > (275 if key == "n" else 115) or v < -5):
                    self.event("abnormal_temp", "bad", f"The {label} reads {v:.0f} °C, which is outside the safe range.")

    def locate(self, s, prev):
        """Work out where in the file the print is, and add it to the sample."""
        sess, idx = self.session, self.session["index"]
        s["f"] = s.get("f") or sess["file"]
        if "pc" not in s:
            s.update(where_in(idx, s.get("d")))
            return
        if s["pc"] != sess["pc"]:
            sess["pc"], sess["active"] = s["pc"], 0.0
        elif prev and s.get("s") == "BUILDING_FROM_SD":
            hot = (s.get("nt") or 0) > 0 and (s.get("n") or 0) >= s["nt"] - 3 and (s.get("b") or 0) >= (s.get("bt") or 0) - 2
            if s["pc"] > 0 or hot:  # the first percent includes homing and heating
                sess["active"] += min(10.0, max(0.0, s["t"] - prev["t"]))
        if idx and idx.get("marks"):
            s.update(where_near(idx, s["pc"], sess["active"], s.get("z0")))

    def watch_position(self, s, prev):
        """Two things only the position can show: a head that has stopped, and a first layer laid in mid-air."""
        sess = self.session
        if s.get("x") is None or not prev or prev.get("x") is None:
            return
        gone = max(abs(s["x"] - prev["x"]), abs(s["y"] - prev["y"]))
        moved = gone > 0.02 or abs(s["z0"] - prev["z0"]) > 0.005
        hot = (s.get("nt") or 0) >= 150 and (s.get("n") or 0) >= s["nt"] - 5
        if s.get("s") != "BUILDING_FROM_SD" or not hot:
            sess["still_since"], sess["air"] = None, 0
            return
        # A stopped head. Only after it has been seen moving while hot, so waiting for the heaters doesn't count.
        if moved:
            sess["still_since"], sess["still_told"] = s["t"], False
        elif sess.get("still_since") and not sess.get("still_told") and s["t"] - sess["still_since"] > 60:
            sess["still_told"] = True
            self.event("head_still", "warn", "The nozzle hasn't moved for a minute while printing. Check the printer: it may be stuck, or waiting for someone.")
        # The first plastic of a print belongs within a millimetre of the bed.
        if s["z0"] < 0.8:
            sess["reached_bed"] = True
        if sess["from_start"] and not sess.get("reached_bed") and not sess.get("air_told"):
            level = s["z0"] <= 15 and abs(s["z0"] - prev["z0"]) < 0.005
            sess["air"] = sess.get("air", 0) + 1 if level and gone > 3 else 0
            if sess["air"] >= 3:
                sess["air_told"] = True
                self.event("air", "warn", f"The nozzle is moving {s['z0']:.1f} mm above the bed and hasn't come down to it yet. If plastic is coming out, cancel the print.")

    def stall_after(self, s):
        """Seconds without progress that count as a stall. One percent of a long print can take many minutes."""
        if "pc" not in s:
            return 120
        idx = self.session["index"]
        wait = max(300.0, 3 * percent_span(idx, s["pc"])[2]) if idx and idx.get("marks") else 2700.0
        return wait + (900 if s["pc"] == 0 else 0)

    def started_name(self, s):
        """The print this helper started, if that is what just began."""
        last = self.started or load_json("started.json", {}).get(self.ip)
        if not last:
            return ""
        name, at = last
        if self.started and self.status:  # we were watching: it has to begin soon after we asked
            return name if 0 <= s["t"] - at < 300 else ""
        est = (find_index(name) or {}).get("est_seconds") or 0  # the helper was restarted during a print
        return name if 0 <= s["t"] - at < 2 * est + 1800 else ""

    def note_started(self, name):
        self.started = (name, time.time())
        with STORE_LOCK:
            last = load_json("started.json", {})
            last[self.ip] = self.started
            try:
                save_json("started.json", last)
            except OSError:
                pass

    def start_session(self, s):
        name = s.get("f") or self.started_name(s)
        idx = find_index(name, s.get("T"))
        if "pc" in s and idx and not idx.get("marks"):
            idx = None  # indexed by an older version, which can't place a percentage
        stamp = time.strftime("%Y%m%d-%H%M%S")
        self.session = {"id": stamp, "file": name, "start": s["t"], "index": idx, "log": [], "last_d": s.get("pc", s.get("d")), "last_frac": 0.0,
                        "pc": s.get("pc"), "active": 0.0, "from_start": not s.get("pc"),
                        "last_move": s["t"], "stalled": False, "log_path": os.path.join("logs", f"{stamp}_{safe_name(name)[:-6]}.jsonl"),
                        "ev0": len(self.events)}
        self.event("start", "info", f"Printing {name or 'a file'}.")

    def write_log(self, s):
        try:
            with open(data_path(self.session["log_path"]), "a", encoding="utf-8") as f:
                f.write(json.dumps(s) + "\n")
        except OSError:
            pass

    def finish(self, s, outcome):
        sess, self.session = self.session, None
        if not sess:
            return
        evs = list(self.events)[sess["ev0"]:]
        result = analyze(sess["log"], sess["index"], evs)
        idx = sess["index"] or {}
        frac = 1.0 if outcome == "completed" else min(1.0, sess["last_frac"])
        entry = {
            "id": sess["id"], "file": sess["file"], "start": sess["start"], "end": s["t"], "seconds": round(s["t"] - sess["start"]),
            "outcome": outcome, "progress": round(frac, 3), "est_seconds": idx.get("est_seconds"),
            "grams": idx.get("grams"), "grams_used": round((idx.get("grams") or 0) * frac, 1) if idx.get("grams") else None,
            "pace": result["metrics"].get("pace"), "findings": result["findings"], "metrics": result["metrics"],
            "events": [e for e in evs if e["kind"] in ("self_pause", "stall", "abnormal_temp", "head_still", "air")], "log": sess["log_path"],
        }
        with STORE_LOCK:
            hist = load_json("history.json", [])
            hist.append(entry)
            save_json("history.json", hist[-500:])
        if outcome == "cancelled":
            self.event("cancelled", "info", f"{sess['file'] or 'The print'} stopped at {frac:.0%}.")

    def event(self, kind, level, msg):
        self.events.append({"t": round(time.time(), 1), "kind": kind, "level": level, "msg": msg, "n": len(self.events)})

    # --- views ---
    def analysis(self, sess):
        """Re-run the rules at most every 10 s; long prints have thousands of samples."""
        cached = sess.get("analysis")
        n_ev = len(self.events)
        if cached and (cached[0] == len(sess["log"]) and cached[1] == n_ev or time.time() - cached[2] < 10):
            return cached[3]
        res = analyze(sess["log"], sess["index"], list(self.events)[sess["ev0"]:])
        sess["analysis"] = (len(sess["log"]), n_ev, time.time(), res)
        return res

    def snapshot(self, since=0.0):
        with self.lock:
            sess = self.session
            log = sess["log"] if sess else []
            base = log if sess else list(self.samples)[-300:]  # the whole print, or the last few minutes when idle
            body = {
                "status": self.status, "error": self.error, "info": self.info, "ambient": self.ambient,
                "samples": [s for s in base if s["t"] > since],
                "events": list(self.events)[-50:],
                "session": None,
            }
            if sess:
                idx = sess["index"]
                body["session"] = {
                    "id": sess["id"], "file": sess["file"], "start": sess["start"], "indexed": bool(idx),
                    "est_seconds": idx and idx["est_seconds"], "grams": idx and idx["grams"],
                    "layers": idx and [[L[1], L[2], L[3]] for L in idx["layers"]],
                    "analysis": self.analysis(sess),
                }
            return body


MONITORS = {}
MONITORS_LOCK = threading.Lock()


def monitor_for(ip):
    with MONITORS_LOCK:
        m = MONITORS.get(ip)
        if not m:
            m = MONITORS[ip] = Monitor(ip)
        m.interest = time.time()
        return m


def parse_position(text):
    """Nozzle X and Y and its height above the bed, or {} when the printer doesn't know."""
    m = re.search(r"X:\s*(-?[\d.]+)\s*Y:\s*(-?[\d.]+)\s*Z:\s*(-?[\d.]+)(?:\s*A:\s*(-?[\d.]+))?", text)
    if not m:
        return {}
    x, y, z = (round(float(v), 2) for v in m.groups()[:3])
    if x == y == z == 0:
        return {}  # not homed since it was switched on
    if x == y == z == 10 and float(m.group(4) or 0) == 5:
        return {}  # the placeholder it sends when its motion board didn't answer
    return {"x": x, "y": y, "z0": z}


def sample_from(temps, state, prog, pos=""):
    s = parse_temps(temps)
    m = re.search(r"MachineStatus:\s*([A-Z_]+)", state)
    s["s"] = m.group(1) if m else None
    m = re.search(r"CurrentFile:[ \t]*([^\r\n]*)", state)
    s["f"] = m.group(1).strip() if m else ""
    m = re.search(r"byte\s+(\d+)\s*/\s*(\d+)", prog)
    if m:
        s["d"], s["T"] = int(m.group(1)), int(m.group(2))
    s.update(parse_position(pos))
    if s.get("T") == 100:
        s["pc"] = s["d"]  # the Aries reports whole percents of the file's lines, as "byte 42/100"
    # The Aries keeps saying BUILDING_FROM_SD while paused (only MoveMode changes), and after finishing until
    # someone closes the message on its screen.
    if s["s"] == "BUILDING_FROM_SD":
        if re.search(r"MoveMode:\s*PAUSED", state):
            s["s"] = "PAUSED"
        elif s.get("pc") == 100 or (s.get("pc", 0) >= 50 and s.get("nt") == 0 and s.get("bt") == 0):
            # it rarely reaches 100, because skipped lines aren't counted; the heaters going off is the better sign
            s["s"] = "BUILDING_COMPLETED"
    m = re.search(r"Layer:\s*(\d+)\s*/\s*(\d+)", prog)
    if m:
        s["L"], s["LT"] = int(m.group(1)), int(m.group(2))
    return s


def status_from_sample(s, info, ip):
    """The /api/status shape the page already understands."""
    st = {"nozzle": s.get("n"), "nozzleTarget": s.get("nt"), "bed": s.get("b"), "bedTarget": s.get("bt"),
          "state": s.get("s"), "file": s.get("f"), "t": s.get("t"), "ip": ip}
    if info:
        st.update(machine=info.get("machine"), name=info.get("name"), firmware=info.get("firmware"))
    if s.get("T"):
        st.update(done=s.get("d"), total=s["T"], percent=round(100.0 * (s.get("d") or 0) / s["T"], 1))
    if s.get("ly") is not None and s.get("ln"):
        st.update(layer=s["ly"] + 1, layers=s["ln"])  # from the file Aries Slice sent
        st["approx"] = bool(s.get("ap"))
    elif s.get("LT"):
        st.update(layer=s.get("L"), layers=s["LT"])
    return st


# ---------------------------------------------------------------------------
# Upkeep: spool, maintenance reminders, learned speed
# ---------------------------------------------------------------------------
MAINTENANCE = [
    {"id": "plate", "label": "Clean the build plate", "hours": 10, "how": "Warm water and dish soap, or isopropyl alcohol. Fingerprints are the top cause of parts not sticking."},
    {"id": "level", "label": "Re-check bed level", "hours": 25, "how": "Print the Level check or use the Leveling helper."},
    {"id": "rods", "label": "Wipe and lubricate rods and the Z screw", "hours": 50, "how": "Wipe old grease off, then a thin coat of PTFE or white lithium grease."},
    {"id": "nozzle", "label": "Inspect the nozzle", "hours": 100, "how": "Look for a worn or widened tip and burnt plastic on the block. Brass nozzles wear; replace if the hole looks oval."},
    {"id": "belts", "label": "Check belt tension", "hours": 100, "how": "Belts should twang, not flop. Loose belts cause wavy walls and layer shifts."},
]


def upkeep_view():
    with STORE_LOCK:
        up = load_json("upkeep.json", {})
        hist = load_json("history.json", [])
    hours = sum((h.get("seconds") or 0) for h in hist) / 3600.0
    items = []
    for m in MAINTENANCE:
        done_at = (up.get("done") or {}).get(m["id"], 0.0)
        since = hours - done_at
        items.append(dict(m, since=round(since, 1), due=since >= m["hours"], left=round(m["hours"] - since, 1)))
    spool = up.get("spool")
    if spool:
        used = sum((h.get("grams_used") or 0) for h in hist if h.get("end", 0) > spool.get("set_at", 0))
        spool = dict(spool, used=round(used, 1), left=round(spool.get("grams", 0) - used, 1))
    paces = [h["pace"] for h in hist if h.get("outcome") == "completed" and h.get("pace")][-8:]
    pace = round(statistics.median(paces), 3) if len(paces) >= 2 else None
    return {"hours": round(hours, 2), "prints": len(hist), "completed": sum(1 for h in hist if h.get("outcome") == "completed"),
            "items": items, "spool": spool, "pace": pace, "pace_from": len(paces)}


def upkeep_update(body):
    with STORE_LOCK:
        up = load_json("upkeep.json", {})
        hist = load_json("history.json", [])
        hours = sum((h.get("seconds") or 0) for h in hist) / 3600.0
        if "done" in body and body["done"] in [m["id"] for m in MAINTENANCE]:
            up.setdefault("done", {})[body["done"]] = hours
        if "spool" in body:
            sp = body["spool"] or None
            if sp:
                grams = float(sp.get("grams") or 0)
                if not 0 < grams <= 5000:
                    raise PrinterError("Spool weight should be between 1 and 5000 g.")
                sp = {"grams": grams, "material": str(sp.get("material") or "PLA")[:20], "set_at": time.time()}
            up["spool"] = sp
        save_json("upkeep.json", up)
    return upkeep_view()


# ---------------------------------------------------------------------------
# Health tests: heater and bed warm-up, part-fan effect on the nozzle
# ---------------------------------------------------------------------------
class Aborted(Exception):
    pass


def step_metrics(series, target):
    """series: [(seconds_from_start, temp)]. Warm-up time, peak rate, overshoot, settling and ripple."""
    if not series:
        return {}
    t_reach = next((t for t, v in series if v >= target - 2), None)
    rate = 0.0
    j = 0
    for i, (t, v) in enumerate(series):
        while series[j][0] < t - 6:
            j += 1
        if t - series[j][0] >= 3:
            rate = max(rate, (v - series[j][1]) / (t - series[j][0]))
    out = {"start": round(series[0][1], 1), "target": target, "rate": round(rate, 2), "reached": t_reach is not None}
    if t_reach is not None:
        after = [(t, v) for t, v in series if t >= t_reach]
        out["time_to_target"] = round(t_reach, 1)
        out["overshoot"] = round(max(0.0, max(v for _, v in after) - target), 1)
        settle = None
        for i, (t, v) in enumerate(after):
            if all(abs(w - target) <= 1.5 for _, w in after[i:]):
                settle = t
                break
        out["settle"] = round(settle, 1) if settle is not None else None
        tail = [v for t, v in after if t >= after[-1][0] - 20]
        out["ripple"] = round(statistics.pstdev(tail), 2) if len(tail) > 2 else None
    return out


def judge_heater(kind, m, base):
    """Plain-language verdicts for a warm-up test, compared with the first run (the baseline)."""
    out = []
    label = "nozzle" if kind == "heater" else "bed"
    limit = 240 if kind == "heater" else 720
    if not m.get("reached"):
        out.append(finding("bad", kind, f"The {label} never reached {m['target']:.0f} °C",
                           f"It got to {m.get('peak', 0):.0f} °C. Check the heater and its wiring; on the bed, a cold room can also do this."))
        return out
    t = m["time_to_target"]
    if base and base.get("time_to_target"):
        r = t / base["time_to_target"]
        if r > 1.25:
            how = f"{r:.1f}× as long as" if r >= 2 else f"{r - 1:.0%} longer than"
            out.append(finding("warn", kind, f"The {label} takes {how} your first test to heat",
                               f"{t:.0f} s now against {base['time_to_target']:.0f} s before. "
                               + ("A missing silicone sock, a draft, or an ageing heater cartridge are the usual causes." if kind == "heater"
                                  else "A colder room or a failing bed heater connection are the usual causes.")))
    if t > limit:
        out.append(finding("warn", kind, f"Slow {label} warm-up", f"{t:.0f} s to reach {m['target']:.0f} °C."))
    if (m.get("overshoot") or 0) > (8 if kind == "heater" else 4):
        out.append(finding("warn", kind, f"The {label} overshoots", f"It went {m['overshoot']:.0f} °C past the target before settling."))
    if (m.get("ripple") or 0) > (1.5 if kind == "heater" else 1.0):
        out.append(finding("warn", kind, f"The {label} temperature wobbles", f"±{m['ripple']:.1f} °C once at temperature."))
    if not out:
        out.append(finding("ok", kind, f"The {label} heater looks healthy",
                           f"{m['start']:.0f} → {m['target']:.0f} °C in {t:.0f} s, peak {m['rate']:.1f} °C/s, overshoot {m.get('overshoot', 0):.0f} °C."))
    return out


def judge_fan(m):
    dip = m["dip"]
    if dip < 1.5:
        return [finding("info", "fan", "The fan barely changes the nozzle temperature",
                        f"It dipped {dip:.1f} °C. That's what a well-insulated nozzle looks like, but also what a fan that doesn't spin looks like. "
                        "Glance at the fan during a print to be sure it turns.")]
    if dip <= 6:
        return [finding("ok", "fan", "The part fan is aimed well", f"The nozzle dipped {dip:.1f} °C with the fan at full and recovered in {m.get('recover') or 0:.0f} s.")]
    lvl = "bad" if dip > 12 else "warn"
    return [finding(lvl, "fan", "The part fan is cooling the nozzle",
                    f"The nozzle dropped {dip:.1f} °C with the fan at full. Air is reaching the heater block: fit or replace the silicone sock and check the duct.")]


def run_test(job, ip, kind, target):
    mon = monitor_for(ip)
    series = []
    t0 = time.time()

    def sample(p):
        if job.get("abort"):
            raise Aborted()
        temps, state = p.cmd("~M105"), p.cmd("~M119")
        s = sample_from(temps, state, "")
        mon.record(s)
        t = round((time.time() - t0) * TIME_SCALE, 1)
        v = s.get("n") if kind != "bed" else s.get("b")
        if v is not None:
            series.append((t, v))
            job["series"].append([t, v])
        job["elapsed"] = t
        return v

    def wait(p, seconds, until=None):
        end = time.time() + seconds / TIME_SCALE
        while time.time() < end:
            v = sample(p)
            if until and v is not None and until(v):
                return True
            time.sleep(1.0 / TIME_SCALE)
        return False

    off = ["~M104 S0", "~M107"] if kind != "bed" else ["~M140 S0"]
    try:
        with PRINTER_LOCK:
            job["state"] = "connecting"
            with Printer(ip, timeout=6) as p:
                if p.state() in ACTIVE:
                    raise PrinterError("The Aries is printing. Run tests when it is idle.")
                job["state"] = "running"
                try:
                    if kind in ("heater", "bed"):
                        p.cmd(f"~M104 S{target:.0f}" if kind == "heater" else f"~M140 S{target:.0f}")
                        job["phase"] = "Heating"
                        limit = 360 if kind == "heater" else 900
                        reached = wait(p, limit, lambda v: v >= target - 2)
                        if reached:
                            job["phase"] = "Holding at temperature"
                            wait(p, 40)
                        m = step_metrics(series, target)
                        m["peak"] = max(v for _, v in series) if series else None
                        with STORE_LOCK:
                            bl = load_json("baselines.json", {})
                            base = bl.get(kind)
                            if m.get("reached") and not base:
                                bl[kind] = dict(m, date=time.time())
                                save_json("baselines.json", bl)
                        job["metrics"], job["baseline"] = m, base
                        job["findings"] = judge_heater(kind, m, base)
                    elif kind == "fan":
                        p.cmd(f"~M104 S{target:.0f}")
                        p.cmd("~M107")
                        job["phase"] = "Heating the nozzle"
                        if not wait(p, 360, lambda v: v >= target - 2):
                            raise PrinterError("The nozzle didn't reach temperature, so the fan test can't run. Try the Heater test.")
                        job["phase"] = "Letting it settle"
                        wait(p, 40)
                        mark = len(series)
                        job["phase"] = "Measuring with the fan off"
                        wait(p, 20)
                        base_vals = [v for _, v in series[mark:]]
                        base_mean = statistics.mean(base_vals)
                        p.cmd("~M106 S255")
                        job["fan_on"] = series[-1][0] if series else 0
                        job["phase"] = "Fan at full"
                        mark = len(series)
                        wait(p, 45)
                        on_vals = [v for _, v in series[mark:]]
                        p.cmd("~M107")
                        job["fan_off"] = series[-1][0] if series else 0
                        job["phase"] = "Fan off, recovering"
                        mark = len(series)
                        wait(p, 45, lambda v: v >= base_mean - 0.5)
                        rec = series[mark:]
                        recover = next((t - job["fan_off"] for t, v in rec if v >= base_mean - 0.5), None)
                        m = {"target": target, "base": round(base_mean, 1), "min": round(min(on_vals), 1),
                             "dip": round(base_mean - min(on_vals), 1), "steady_offset": round(base_mean - statistics.mean(on_vals[-10:]), 1),
                             "recover": round(recover, 1) if recover is not None else None}
                        with STORE_LOCK:
                            bl = load_json("baselines.json", {})
                            base = bl.get("fan")
                            if not base:
                                bl["fan"] = dict(m, date=time.time())
                                save_json("baselines.json", bl)
                        job["metrics"], job["baseline"] = m, base
                        job["findings"] = judge_fan(m)
                finally:
                    for c in off:
                        try:
                            p.cmd(c)
                        except OSError:
                            pass
        job["state"] = "done"
        job["phase"] = "Done. Heaters are off."
    except Aborted:
        job["state"] = "stopped"
        job["phase"] = "Stopped. Heaters are off."
    except (PrinterError, OSError) as e:
        job["state"] = "error"
        job["message"] = str(e)


# ---------------------------------------------------------------------------
# Leveling helper: home, move the nozzle over each leveling point, raise, motors off
# ---------------------------------------------------------------------------
LEVEL_POINTS = [(x, y) for y in (70, 0, -70) for x in (-70, 0, 70)]  # same grid as the Level check print


def level_move(ip, action, point=None, z=0.0):
    mon = monitor_for(ip)
    with PRINTER_LOCK:
        with Printer(ip, timeout=8) as p:
            if p.state() in ACTIVE:
                raise PrinterError("The Aries is printing. Leveling moves are only allowed when it is idle.")
            if action == "home":
                p.cmd("~G28", timeout=90)
                mon.homed = True
                return {"ok": True, "msg": "Homed."}
            if action == "point":
                if not mon.homed:
                    raise PrinterError("Home the printer first.")
                if point is None or not 0 <= point < len(LEVEL_POINTS):
                    raise PrinterError("Unknown leveling point.")
                x, y = LEVEL_POINTS[point]
                z = min(1.0, max(0.0, z))
                for c in ("~G90", "~G1 Z5 F600", f"~G1 X{x} Y{y} F3000", f"~G1 Z{z:.2f} F200"):
                    p.cmd(c, timeout=30)
                return {"ok": True, "msg": f"Nozzle over point {point + 1} ({x}, {y})."}
            if action == "raise":
                p.cmd("~G90")
                p.cmd("~G1 Z10 F600", timeout=30)
                return {"ok": True, "msg": "Raised 10 mm."}
            if action == "off":
                p.cmd("~G90")
                p.cmd("~G1 Z10 F600", timeout=30)
                p.cmd("~M18")
                mon.homed = False
                return {"ok": True, "msg": "Motors off. You can move the head by hand."}
    raise PrinterError("Unknown action.")


def probe_raw(ip):
    """Read-only: every information command the Aries answers, verbatim."""
    out = {}
    with PRINTER_LOCK:
        with Printer(ip, timeout=5) as p:
            for c in ("~M115", "~M105", "~M119", "~M27", "~M114"):
                out[c] = p.cmd(c).strip()
    return out




def run_job(job_id, ip, name, data, start):
    job = JOBS[job_id]

    def progress(sent, total):
        job.update(sent=sent, total=total)

    remember_index(name, data)
    try:
        with PRINTER_LOCK:
            job["state"] = "connecting"
            with Printer(ip, timeout=8) as p:
                if p.state() in ACTIVE:
                    raise PrinterError("The Aries is in the middle of a print. Wait for it to finish or cancel it first.")
                job["state"] = "uploading"
                t0 = time.time()
                p.upload(name, data, progress)
                job["seconds"] = round(time.time() - t0, 1)
                if start:
                    job["state"] = "starting"
                    p.start(name)
                    monitor_for(ip).note_started(name)
                job["log"] = [[c, r.strip()[:300]] for c, r in p.log]
        job["state"] = "printing" if start else "uploaded"
        if start:
            monitor_for(ip).last_poll = 0  # sample right away so the session starts with the print
    except (PrinterError, OSError) as e:
        job["state"] = "error"
        job["message"] = str(e)


class Handler(BaseHTTPRequestHandler):
    server_version = "AriesLink/" + VERSION
    allowed_hosts = set()

    def log_message(self, fmt, *args):
        if self.path.startswith("/api/") and not self.path.startswith(("/api/status", "/api/job", "/api/telemetry")):
            sys.stderr.write("  " + (fmt % args) + "\n")

    def _host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0].lower()
        return host in self.allowed_hosts

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _guard_api(self):
        # Blocks other websites from driving your printer: only same-origin pages that send our header get through.
        if not self._host_ok():
            self._json(403, {"error": "Unknown host name."})
            return False
        origin = self.headers.get("Origin")
        if origin and urlparse(origin).hostname not in self.allowed_hosts:
            self._json(403, {"error": "Requests from other websites are not allowed."})
            return False
        if self.headers.get("X-Aries-Link") != "1":
            self._json(403, {"error": "Missing X-Aries-Link header."})
            return False
        return True

    def do_GET(self):
        url = urlparse(self.path)
        if url.path.startswith("/api/"):
            if not self._guard_api():
                return
            q = {k: v[0] for k, v in parse_qs(url.query).items()}
            try:
                if url.path == "/api/hello":
                    return self._json(200, {"ok": True, "version": VERSION, "default": self.server.default_printer})
                if url.path == "/api/scan":
                    return self._json(200, scan())
                if url.path == "/api/status":
                    ip = check_ip(q.get("ip", ""))
                    mon = monitor_for(ip)
                    if mon.status and time.time() - mon.status["t"] < 15:
                        return self._json(200, status_from_sample(mon.status, mon.info, ip))
                    if not PRINTER_LOCK.acquire(timeout=0.2):
                        return self._json(200, {"busy": True})
                    try:
                        with Printer(ip, timeout=4) as p:
                            st = p.status()
                        if mon.info is None:
                            mon.info = {k: st.get(k) for k in ("machine", "name", "firmware")}
                        return self._json(200, st)
                    finally:
                        PRINTER_LOCK.release()
                if url.path == "/api/telemetry":
                    mon = monitor_for(check_ip(q.get("ip", "")))
                    try:
                        since = float(q.get("since") or 0)
                    except ValueError:
                        since = 0.0
                    return self._json(200, mon.snapshot(since))
                if url.path == "/api/probe":
                    return self._json(200, probe_raw(check_ip(q.get("ip", ""))))
                if url.path == "/api/history":
                    with STORE_LOCK:
                        hist = load_json("history.json", [])
                    return self._json(200, {"history": list(reversed(hist[-100:]))})
                if url.path == "/api/log":
                    with STORE_LOCK:
                        hist = load_json("history.json", [])
                    h = next((x for x in hist if x.get("id") == q.get("id")), None)
                    if not h:
                        return self._json(404, {"error": "No such print."})
                    samples = []
                    try:
                        with open(data_path(h["log"]), encoding="utf-8") as f:
                            samples = [json.loads(line) for line in f if line.strip()]
                    except (OSError, ValueError):
                        pass
                    idx = find_index(h.get("file"))
                    return self._json(200, {"print": h, "samples": samples, "layers": idx and [[L[1], L[2], L[3]] for L in idx["layers"]]})
                if url.path == "/api/upkeep":
                    return self._json(200, upkeep_view())
                if url.path == "/api/baselines":
                    with STORE_LOCK:
                        return self._json(200, load_json("baselines.json", {}))
                if url.path == "/api/job":
                    job = JOBS.get(q.get("id", ""))
                    return self._json(200 if job else 404, job or {"error": "No such job."})
            except PrinterError as e:
                return self._json(502, {"error": str(e)})
            except OSError as e:
                return self._json(502, {"error": f"Lost the connection to the printer ({e})."})
            return self._json(404, {"error": "Not found."})
        if not self._host_ok():
            self.send_error(403)
            return
        entry = WEB_FILES.get(url.path)
        if not entry:
            self.send_error(404)
            return
        path = os.path.join(WEB_DIR, entry[0])
        try:
            with open(path, "rb") as f:
                body = f.read()
        except OSError:
            self.send_error(404, "Missing " + entry[0])
            return
        self.send_response(200)
        self.send_header("Content-Type", entry[1])
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        url = urlparse(self.path)
        if not url.path.startswith("/api/") or not self._guard_api():
            if not url.path.startswith("/api/"):
                self.send_error(404)
            return
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            if url.path == "/api/upkeep":
                n = int(self.headers.get("Content-Length") or 0)
                if not 0 < n < 65536:
                    return self._json(400, {"error": "Bad request."})
                try:
                    body = json.loads(self.rfile.read(n))
                except ValueError:
                    return self._json(400, {"error": "Bad JSON."})
                return self._json(200, upkeep_update(body if isinstance(body, dict) else {}))
            if url.path == "/api/baselines/reset":
                with STORE_LOCK:
                    bl = load_json("baselines.json", {})
                    bl.pop(q.get("kind", ""), None)
                    save_json("baselines.json", bl)
                return self._json(200, {"ok": True})
            if url.path == "/api/test/stop":
                job = JOBS.get(q.get("id", ""))
                if job:
                    job["abort"] = True
                return self._json(200, {"ok": bool(job)})
            ip = check_ip(q.get("ip", ""))
            if url.path == "/api/test":
                kind = q.get("kind", "")
                if kind not in ("heater", "bed", "fan"):
                    return self._json(400, {"error": "Unknown test."})
                try:
                    target = float(q.get("target") or (60 if kind == "bed" else 200))
                except ValueError:
                    return self._json(400, {"error": "Bad temperature."})
                lo, hi = (40, 100) if kind == "bed" else (150, 240)
                if not lo <= target <= hi:
                    return self._json(400, {"error": f"Pick a temperature between {lo} and {hi} °C."})
                job_id = uuid.uuid4().hex[:12]
                with JOBS_LOCK:
                    JOBS[job_id] = {"id": job_id, "kind": kind, "state": "queued", "phase": "Waiting for the printer", "target": target, "series": [], "elapsed": 0}
                threading.Thread(target=run_test, args=(JOBS[job_id], ip, kind, target), daemon=True).start()
                return self._json(200, JOBS[job_id])
            if url.path == "/api/level":
                try:
                    point = int(q["point"]) if "point" in q else None
                    z = float(q.get("z") or 0)
                except ValueError:
                    return self._json(400, {"error": "Bad point."})
                return self._json(200, level_move(ip, q.get("action", ""), point, z))
            if url.path == "/api/send":
                n = int(self.headers.get("Content-Length") or 0)
                if n <= 0 or n > MAX_UPLOAD:
                    return self._json(400, {"error": "Empty or oversized file."})
                data = b""
                while len(data) < n:
                    chunk = self.rfile.read(min(1 << 20, n - len(data)))
                    if not chunk:
                        break
                    data += chunk
                name = safe_name(q.get("name", "print"))
                job_id = uuid.uuid4().hex[:12]
                with JOBS_LOCK:
                    JOBS[job_id] = {"id": job_id, "state": "queued", "sent": 0, "total": len(data), "name": name, "start": q.get("start") == "1"}
                threading.Thread(target=run_job, args=(job_id, ip, name, data, q.get("start") == "1"), daemon=True).start()
                return self._json(200, JOBS[job_id])
            if url.path == "/api/control":
                cmd = {"pause": "~M25", "resume": "~M24", "cancel": "~M26"}.get(q.get("action", ""))
                if not cmd:
                    return self._json(400, {"error": "Unknown action."})
                if q.get("action") == "pause":
                    monitor_for(ip).commanded_pause = time.time()
                with PRINTER_LOCK:
                    with Printer(ip, timeout=6) as p:
                        reply = p.cmd(cmd)
                monitor_for(ip).last_poll = 0
                return self._json(200, {"ok": True, "reply": reply.strip()})
        except PrinterError as e:
            return self._json(502, {"error": str(e)})
        except OSError as e:
            return self._json(502, {"error": f"Lost the connection to the printer ({e})."})
        return self._json(404, {"error": "Not found."})


def main():
    ap = argparse.ArgumentParser(description="Send prints from Aries Slice to a Voxelab Aries over Wi-Fi.")
    ap.add_argument("--port", type=int, default=8642, help="local web port (default 8642)")
    ap.add_argument("--printer", default="", help="printer IP to fill in (optional)")
    ap.add_argument("--lan", action="store_true", help="let other devices on your Wi-Fi open the slicer too")
    ap.add_argument("--no-browser", action="store_true", help="don't open a browser window")
    a = ap.parse_args()

    if not os.path.exists(os.path.join(WEB_DIR, "index.html")):
        print("Aries Slice's index.html was not found next to this script (or in a 'web' folder).")
        sys.exit(1)
    bind = "0.0.0.0" if a.lan else "127.0.0.1"
    Handler.allowed_hosts = {"localhost", "127.0.0.1"}
    if a.lan:
        Handler.allowed_hosts.update(local_ips())
        Handler.allowed_hosts.add(socket.gethostname().lower())
    try:
        httpd = ThreadingHTTPServer((bind, a.port), Handler)
    except OSError as e:
        print(f"Could not use port {a.port} ({e}). Is Aries Link already running? Try --port 8643.")
        sys.exit(1)
    httpd.default_printer = a.printer
    print(f"  Print history and test results are kept in {DATA_DIR}")
    url = f"http://localhost:{a.port}/"
    print(f"Aries Link {VERSION} is running.")
    print(f"  Open {url} in your browser.")
    if a.lan:
        for ip in local_ips():
            print(f"  On your phone or tablet: http://{ip}:{a.port}/")
    print("  Keep this window open while you print. Press Ctrl+C to stop.")
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
