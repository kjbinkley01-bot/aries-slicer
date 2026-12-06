"""Fake Voxelab Aries for tests: speaks the FlashForge TCP protocol on port 8899 and checks uploads strictly."""
import os, re, socket, struct, sys, threading, time, zlib

OUT = sys.argv[1] if len(sys.argv) > 1 else "/tmp/fake_aries"
os.makedirs(OUT, exist_ok=True)
STATE = {"status": "READY", "file": "", "done": 0, "total": 0, "nozzle": 24.0, "bed": 23.0, "tn": 0, "tb": 0, "controlled": False}
LOCK = threading.Lock()
LOG = open(os.path.join(OUT, "log.txt"), "a")


def log(*a):
    LOG.write(" ".join(str(x) for x in a) + "\n"); LOG.flush()


def printer_tick():
    while True:
        time.sleep(0.2)
        with LOCK:
            if STATE["status"] == "BUILDING_FROM_SD":
                STATE["done"] = min(STATE["total"], STATE["done"] + max(1, STATE["total"] // 300))
                STATE["nozzle"] = min(STATE["tn"], STATE["nozzle"] + 20)
                STATE["bed"] = min(STATE["tb"], STATE["bed"] + 8)
                if STATE["done"] >= STATE["total"]:
                    STATE["status"] = "BUILDING_COMPLETED"


def recv_exact(c, n):
    buf = b""
    while len(buf) < n:
        chunk = c.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("closed")
        buf += chunk
    return buf


def handle(c, addr):
    f = b""
    try:
        while True:
            while b"\n" not in f:
                chunk = c.recv(4096)
                if not chunk:
                    return
                f += chunk
            line, f = f.split(b"\n", 1)
            line = line.decode().strip()
            log("CMD", line)
            m = re.match(r"^~(G|M)(\d+)(.*)$", line)
            if not m:
                c.sendall(b"invalid cmd: " + line.encode() + b"\r\n"); continue
            code = m.group(1) + m.group(2); args = m.group(3).strip()
            r = f"CMD {code} Received.\r\n"
            with LOCK:
                if code == "M601":
                    r += "Control Success.\r\nok\r\n"
                elif code == "M602":
                    r += "Control Release.\r\nok\r\n"
                elif code == "M115":
                    r += "Machine Type: Voxelab Aries\r\nMachine Name: Aries\r\nFirmware: v1.1.3\r\nSN: SNTEST\r\nX: 200 Y: 200 Z: 200\r\nTool Count: 1\r\nMac Address: 88:A9:A7:00:00:01\r\nok\r\n"
                elif code == "M105":
                    r += f"T0:{STATE['nozzle']:.0f} /{STATE['tn']} B:{STATE['bed']:.0f} /{STATE['tb']}\r\nok\r\n"
                elif code == "M119":
                    r += f"Endstop: X-max:0 Y-max:0 Z-min:0\r\nMachineStatus: {STATE['status']}\r\nMoveMode: READY\r\nStatus: S:0 L:0 J:0 F:0\r\nLED: 1\r\nCurrentFile: {STATE['file']}\r\nok\r\n"
                elif code == "M27":
                    r += f"SD printing byte {STATE['done']}/{max(STATE['total'], 100)}\r\nLayer: {STATE['done'] * 50 // max(1, STATE['total'])}/50\r\nok\r\n"
                elif code == "M25":
                    STATE["status"] = "PAUSED"; r += "ok\r\n"
                elif code == "M24":
                    STATE["status"] = "BUILDING_FROM_SD"; r += "ok\r\n"
                elif code == "M26":
                    STATE.update(status="READY", file="", done=0, total=0, tn=0, tb=0); r += "ok\r\n"
                elif code == "M23":
                    name = args.split("0:/user/")[-1]
                    path = os.path.join(OUT, name)
                    if not os.path.exists(path):
                        r += "Open gcode file failed: " + name + "\r\nok\r\n"
                    else:
                        size = os.path.getsize(path)
                        STATE.update(status="BUILDING_FROM_SD", file=name, done=0, total=size, tn=205, tb=60)
                        r += f"File opened: {name} Size: {size}\r\nFile selected\r\nok\r\n"
                elif code == "M28":
                    mm = re.match(r"^\s*(\d+)\s+(0:/user/([^\s]+))", args)
                    if not mm:
                        c.sendall((r + "invalid args: " + args + "\r\nok\r\n").encode()); continue
                    size, name = int(mm.group(1)), mm.group(3)
                    c.sendall((r + f"Writing to file: {mm.group(2)}\r\nok\r\n").encode())
                    data = b""; seq = 0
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
                        data += body; seq += 1
                    open(os.path.join(OUT, name), "wb").write(data)
                    log("SAVED", name, len(data), "packets", seq)
                    continue
                elif code == "M29":
                    r += "Done saving file.\r\nok\r\n"
                else:
                    r += "ok\r\n"
            c.sendall(r.encode())
    except Exception as e:
        log("ERROR", repr(e))
    finally:
        c.close()


def main():
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", 8899)); s.listen(8)
    threading.Thread(target=printer_tick, daemon=True).start()
    print("fake aries on 8899", flush=True)
    while True:
        c, a = s.accept()
        threading.Thread(target=handle, args=(c, a), daemon=True).start()


main()
