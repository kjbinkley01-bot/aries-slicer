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
"""
import argparse
import ipaddress
import json
import os
import re
import select
import socket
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

VERSION = "1.0.0"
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
        return parse_status(info, temps, state, prog)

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
PRINTER_LOCK = threading.Lock()


def run_job(job_id, ip, name, data, start):
    job = JOBS[job_id]

    def progress(sent, total):
        job.update(sent=sent, total=total)

    try:
        with PRINTER_LOCK:
            job["state"] = "connecting"
            with Printer(ip, timeout=8) as p:
                m = re.search(r"MachineStatus:\s*([A-Z_]+)", p.cmd("~M119"))
                if m and m.group(1) in ("BUILDING_FROM_SD", "PAUSED"):
                    raise PrinterError("The Aries is in the middle of a print. Wait for it to finish or cancel it first.")
                job["state"] = "uploading"
                t0 = time.time()
                p.upload(name, data, progress)
                job["seconds"] = round(time.time() - t0, 1)
                if start:
                    job["state"] = "starting"
                    p.start(name)
                job["log"] = [[c, r.strip()[:300]] for c, r in p.log]
        job["state"] = "printing" if start else "uploaded"
    except (PrinterError, OSError) as e:
        job["state"] = "error"
        job["message"] = str(e)


class Handler(BaseHTTPRequestHandler):
    server_version = "AriesLink/" + VERSION
    allowed_hosts = set()

    def log_message(self, fmt, *args):
        if self.path.startswith("/api/") and not self.path.startswith(("/api/status", "/api/job")):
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
                    if not PRINTER_LOCK.acquire(timeout=0.2):
                        return self._json(200, {"busy": True})
                    try:
                        with Printer(ip, timeout=4) as p:
                            return self._json(200, p.status())
                    finally:
                        PRINTER_LOCK.release()
                if url.path == "/api/job":
                    job = JOBS.get(q.get("id", ""))
                    return self._json(200 if job else 404, job or {"error": "No such job."})
            except PrinterError as e:
                return self._json(502, {"error": str(e)})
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
            ip = check_ip(q.get("ip", ""))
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
                with PRINTER_LOCK:
                    with Printer(ip, timeout=6) as p:
                        reply = p.cmd(cmd)
                return self._json(200, {"ok": True, "reply": reply.strip()})
        except PrinterError as e:
            return self._json(502, {"error": str(e)})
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
