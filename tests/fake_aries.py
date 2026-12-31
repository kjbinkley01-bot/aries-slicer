"""Fake Voxelab Aries for tests. Speaks the FlashForge TCP protocol on port 8899, checks uploads strictly,
and simulates heaters, the part fan, motion and printing so Aries Link's diagnostics have something to read.

    python3 fake_aries.py OUT_DIR [--speed 20] [--fault fan-cools|thermistor|cold-bed|slow-heater|runout|slow-print]...

--speed runs simulated time faster than the wall clock (heating, printing). Faults make the fake misbehave
the way a real printer with that problem would.
"""
import argparse
import bisect
import os
import random
import re
import socket
import struct
import threading
import time
import zlib

ap = argparse.ArgumentParser()
ap.add_argument("out", nargs="?", default="/tmp/fake_aries")
ap.add_argument("--speed", type=float, default=1.0)
ap.add_argument("--fault", action="append", default=[])
ap.add_argument("--port", type=int, default=8899)
ap.add_argument("--drop-every", type=float, default=0, help="hang up on every connection after this many seconds, like flaky Wi-Fi")
A = ap.parse_args()
OUT, SPEED, FAULTS = A.out, A.speed, set(A.fault)
os.makedirs(OUT, exist_ok=True)
AMBIENT = 21.0

STATE = {"status": "READY", "file": "", "done": 0.0, "total": 0, "est": 1.0, "nozzle": AMBIENT, "bed": AMBIENT - 0.5,
         "tn": 0.0, "tb": 0.0, "fan": 0.0, "fans": [], "x": 0.0, "y": 0.0, "z": 0.0, "homed": False, "motors": False,
         "runout_done": False, "lines": [], "rows": 0, "path": [],  "integ_n": 0.0, "integ_b": 0.0}
LOCK = threading.Lock()
LOG = open(os.path.join(OUT, "log.txt"), "a")


def log(*a):
    LOG.write(" ".join(str(x) for x in a) + "\n")
    LOG.flush()


def heater(temp, target, integ, dt, pmax, loss, kp, ki, extra_loss=0.0):
    """First-order plant with a PI controller: C dT/dt = P - loss (T - ambient)."""
    if target <= 0:
        p, integ = 0.0, 0.0
    else:
        e = target - temp
        if abs(e) < 10:  # anti-windup: only integrate near the target
            integ = max(-500.0, min(500.0, integ + e * dt))
        p = max(0.0, min(pmax, kp * e + ki * integ))
    temp += (p - (loss + extra_loss) * (temp - AMBIENT)) * dt
    return temp, integ


def fan_at(byte):
    fan = 0.0
    for b, f in STATE["fans"]:
        if b > byte:
            break
        fan = f
    return fan


def tick():
    last = time.time()
    while True:
        time.sleep(0.05)
        now = time.time()
        dt = (now - last) * SPEED
        last = now
        with LOCK:
            S = STATE
            printing = S["status"] == "BUILDING_FROM_SD"
            if printing:
                pace = 1.25 if "slow-print" in FAULTS else 1.0
                S["done"] = min(S["total"], S["done"] + S["total"] / (S["est"] * pace) * dt)
                S["fan"] = fan_at(S["done"])
                if "runout" in FAULTS and not S["runout_done"] and S["done"] > 0.4 * S["total"]:
                    S["status"], S["runout_done"] = "PAUSED", True
                if S["done"] >= S["total"]:
                    # the real one keeps saying BUILDING_FROM_SD at 100% until its message is closed
                    S["status"], S["tn"], S["tb"], S["fan"] = "FINISHED", 0.0, 0.0, 0.0
            steps = max(1, int(dt / 0.05))
            for _ in range(steps):
                h = dt / steps
                fan_loss = S["fan"] * (0.02 if "fan-cools" in FAULTS else 0.004)
                pmax = 2.2 if "slow-heater" in FAULTS else 4.0
                S["nozzle"], S["integ_n"] = heater(S["nozzle"], S["tn"], S["integ_n"], h, pmax, 0.012, 0.25, 0.02, fan_loss)
                bpmax, bloss = (0.24, 0.0062) if "cold-bed" in FAULTS else (0.4, 0.004)
                S["bed"], S["integ_b"] = heater(S["bed"], S["tb"], S["integ_b"], h, bpmax, bloss, 0.15, 0.004)


def recv_exact(c, n):
    buf = b""
    while len(buf) < n:
        chunk = c.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


def temps_line():
    n = STATE["nozzle"] + random.uniform(-0.4, 0.4)
    if "thermistor" in FAULTS and STATE["tn"] > 0 and random.random() < 0.05:
        n -= 30
    return f"T0:{n:.0f} /{STATE['tn']:.0f} B:{STATE['bed'] + random.uniform(-0.2, 0.2):.0f}/{STATE['tb']:.0f}"


def path_of(data):
    """(byte, x, y, z) after every move the printer would run, starting from the bottom after homing."""
    out, x, y, z, off = [(0, -90.0, -90.0, 200.0)], -90.0, -90.0, 200.0, 0
    for line in data.split(b"\n"):
        if b";" not in line and line[:2] in (b"G0", b"G1"):
            for k, v in re.findall(rb"([XYZ])(-?[\d.]+)", line):
                if k == b"X":
                    x = float(v)
                elif k == b"Y":
                    y = float(v)
                else:
                    z = float(v)
            out.append((off, x, y, z))
        off += len(line) + 1
    return out


def where():
    S = STATE
    if S["status"] in ("BUILDING_FROM_SD", "PAUSED"):
        i = max(0, bisect.bisect_right(S["path"], (S["done"], 999.0)) - 1)
        return S["path"][i][1:]
    if S["path"]:
        return 94.9971, 94.9971, 216.6  # parked, bed at the bottom
    return S["x"], S["y"], S["z"]


def start_file(name):
    path = os.path.join(OUT, name)
    data = open(path, "rb").read()
    m = re.search(rb";TIME:(\d+)", data)
    est = float(m.group(1)) if m else 600.0
    fans, off, lines, total = [], 0, [], 0
    for line in data.split(b"\n"):
        if b";" in line:
            pass
        elif line.startswith(b"M106"):
            mm = re.search(rb"S(\d+)", line)
            fans.append((off, int(mm.group(1)) / 255 if mm else 1.0))
        elif line.startswith(b"M107"):
            fans.append((off, 0.0))
        if b";" not in line:  # skipped lines aren't counted, but they are in the total
            lines.append(off)
        total += 1
        off += len(line) + 1
    # the print starts after heating; here we heat instantly to target so progress begins right away
    STATE.update(status="BUILDING_FROM_SD", file=name, done=0.0, total=len(data), est=est, tn=210.0, tb=60.0,
                 nozzle=210.0, bed=60.0 if "cold-bed" not in FAULTS else 50.0, fans=fans, lines=lines, rows=total, path=path_of(data), runout_done=False, integ_n=0.0, integ_b=0.0)


def handle(c, addr):
    f = b""
    born = time.time()
    try:
        while True:
            while b"\n" not in f:
                chunk = c.recv(4096)
                if not chunk:
                    return
                f += chunk
            line, f = f.split(b"\n", 1)
            line = line.decode().strip()
            if not re.match(r"^~M(105|119|27|601|602|115)\b", line):
                log("CMD", line)
            m = re.match(r"^~(G|M)(\d+)(.*)$", line)
            if not m:
                c.sendall(b"invalid cmd: " + line.encode() + b"\r\n")
                continue
            code = m.group(1) + m.group(2)
            args = m.group(3).strip()
            r = f"CMD {code} Received.\r\n"
            with LOCK:
                S = STATE
                if code == "M601":
                    r += "Control Success.\r\nok\r\n"
                elif code == "M602":
                    r += "Control Release.\r\nok\r\n"
                elif code == "M115":
                    r += "Machine Type: Voxelab Aries\r\nMachine Name: Aries\r\nFirmware: v1.1.3\r\nSN: SNTEST\r\nX: 200 Y: 200 Z: 200\r\nTool Count: 1\r\nMac Address: 88:A9:A7:00:00:01\r\nok\r\n"
                elif code == "M105":
                    r += temps_line() + "\r\nok\r\n"
                elif code == "M119":
                    r += f"Endstop: X-max:0 Y-max:0 Z-max:1\r\nMachineStatus: {'READY' if S['status'] == 'READY' else 'BUILDING_FROM_SD'}\r\nMoveMode: { {'READY': 'READY', 'PAUSED': 'PAUSED'}.get(S['status'], 'MOVING') }\r\nStatus: S:0 L:0 J:0 F:0\r\nok\r\n"
                elif code == "M27":
                    # whole percents of the file's lines, exactly as firmware v1.1.3 does it
                    n = S["rows"]
                    pc = 0 if not n else bisect.bisect_right(S["lines"], S["done"]) * 100 // n
                    r += f"SD printing byte {pc}/100\r\nok\r\n"
                elif code == "M114":
                    px, py, pz = where()
                    r += f"X:{px:g} Y:{py:g} Z:{pz:g} A:0 B:0\r\nok\r\n"
                elif code == "M104":
                    mm = re.search(r"S(\d+(?:\.\d+)?)", args)
                    S["tn"] = float(mm.group(1)) if mm else 0.0
                    r += "ok\r\n"
                elif code == "M140":
                    mm = re.search(r"S(\d+(?:\.\d+)?)", args)
                    S["tb"] = float(mm.group(1)) if mm else 0.0
                    r += "ok\r\n"
                elif code == "M106":
                    mm = re.search(r"S(\d+)", args)
                    S["fan"] = int(mm.group(1)) / 255 if mm else 1.0
                    r += "ok\r\n"
                elif code == "M107":
                    S["fan"] = 0.0
                    r += "ok\r\n"
                elif code == "G28":
                    S.update(x=0.0, y=0.0, z=0.0, homed=True, motors=True)
                    r += "ok\r\n"
                elif code in ("G90", "G91", "M17"):
                    S["motors"] = S["motors"] or code == "M17"
                    r += "ok\r\n"
                elif code == "M18":
                    S.update(motors=False, homed=False)
                    r += "ok\r\n"
                elif code == "G1":
                    for k, v in re.findall(r"([XYZ])(-?\d+(?:\.\d+)?)", args):
                        v = float(v)
                        if k in "XY" and not -100 <= v <= 100:
                            raise AssertionError(f"move off the bed: {k}{v}")
                        if k == "Z" and v < 0:
                            raise AssertionError(f"move into the bed: Z{v}")
                        S[k.lower()] = v
                    if not S["homed"]:
                        raise AssertionError("G1 before G28")
                    r += "ok\r\n"
                elif code == "M25":
                    S["status"] = "PAUSED"
                    r += "ok\r\n"
                elif code == "M24":
                    S["status"] = "BUILDING_FROM_SD"
                    r += "ok\r\n"
                elif code == "M26":
                    S.update(status="READY", file="", done=0.0, total=0, tn=0.0, tb=0.0, fan=0.0, fans=[])
                    r += "ok\r\n"
                elif code == "M23":
                    name = args.split("0:/user/")[-1]
                    if not os.path.exists(os.path.join(OUT, name)):
                        r += "Open gcode file failed: " + name + "\r\nok\r\n"
                    else:
                        start_file(name)
                        r += f"File opened: {name} Size: {S['total']}\r\nFile selected\r\nok\r\n"
                elif code == "M28":
                    mm = re.match(r"^\s*(\d+)\s+(0:/user/([^\s]+))", args)
                    if not mm:
                        c.sendall((r + "invalid args: " + args + "\r\nok\r\n").encode())
                        continue
                    size, name = int(mm.group(1)), mm.group(3)
                    c.sendall((r + f"Writing to file: {mm.group(2)}\r\nok\r\n").encode())
                    data = b""
                    seq = 0
                    while len(data) < size:
                        pkt = (f + recv_exact(c, max(0, 4112 - len(f))))[:4112] if f else recv_exact(c, 4112)
                        f = b""
                        magic, s, n, crc = struct.unpack(">IIII", pkt[:16])
                        body = pkt[16:16 + n]
                        assert magic == 0x5A5AA5A5, hex(magic)
                        assert s == seq, (s, seq)
                        assert n <= 4096
                        assert zlib.crc32(body) & 0xFFFFFFFF == crc, "crc"
                        assert pkt[16 + n:] == b"\0" * (4096 - n), "padding"
                        data += body
                        seq += 1
                    open(os.path.join(OUT, name), "wb").write(data)
                    log("SAVED", name, len(data), "packets", seq)
                    continue
                elif code == "M29":
                    r += "Done saving file.\r\nok\r\n"
                else:
                    r += "ok\r\n"
            c.sendall(r.encode())
            if A.drop_every and time.time() - born > A.drop_every:
                log("DROP")
                return
    except Exception as e:
        log("ERROR", repr(e))
    finally:
        c.close()


def main():
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", A.port))
    s.listen(8)
    threading.Thread(target=tick, daemon=True).start()
    print(f"fake aries on {A.port} speed x{SPEED} faults {sorted(FAULTS) or 'none'}", flush=True)
    while True:
        c, a = s.accept()
        threading.Thread(target=handle, args=(c, a), daemon=True).start()


main()
