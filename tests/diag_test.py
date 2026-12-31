"""Unit tests for Aries Link's diagnostics: G-code index, analysis rules, health-test verdicts, print sessions.

    node tests/make_gcode.js > /tmp/table.gcode   (done automatically if node is available)
    python3 tests/diag_test.py
"""
import json
import math
import os
import random
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
TMP = tempfile.mkdtemp(prefix="aries-link-test-")
os.environ["ARIES_LINK_DATA"] = TMP
sys.path.insert(0, os.path.dirname(HERE))
import aries_link as L  # noqa: E402


def sliced_gcode():
    js = ("const A=require('./slicer.js');const fs=require('fs');const t=fs.readFileSync('tests/table.stl');"
          "const r=A.slice(A.parseSTL(t.buffer.slice(t.byteOffset,t.byteOffset+t.length)),{});"
          "process.stdout.write(A.toGcode(r,{name:'table'}).text)")
    return subprocess.run(["node", "-e", js], cwd=os.path.dirname(HERE), check=True, capture_output=True).stdout


def print_samples(n=300, nozzle=lambda i, s: 0.0, bed=lambda i, s: 0.0, idx=None, dt=2.0, rate=1.0):
    """A synthetic print: heated, steady, with error functions added to nozzle and bed readings."""
    out = []
    size = idx["size"] if idx else 100000
    for i in range(n):
        d = int(min(size, size * i / n * rate))
        s = {"t": 1000.0 + i * dt, "nt": 210.0, "bt": 60.0, "s": "BUILDING_FROM_SD", "f": "table.gcode", "d": d, "T": size}
        s.update(L.where_in(idx, d) if idx else {"ty": 3, "fan": 1.0 if i > n // 3 else 0.0, "fl": 6.0})
        s["n"] = 210.0 + random.uniform(-0.6, 0.6) + nozzle(i, s)
        s["b"] = 60.0 + random.uniform(-0.3, 0.3) + bed(i, s)
        out.append(s)
    return out


class IndexTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.data = sliced_gcode()
        cls.idx = L.gcode_index(cls.data, "table.gcode")

    def test_layers_and_features(self):
        layers = self.idx["layers"]
        self.assertEqual(len(layers), self.data.count(b";LAYER:"))
        self.assertTrue(all(b[0] > a[0] for a, b in zip(layers, layers[1:])), "layer offsets increase")
        self.assertTrue(all(b[3] >= a[3] for a, b in zip(layers, layers[1:])), "estimated time increases")
        types = {s[2] for s in self.idx["segs"]}
        for t in (0, 1, 2, 3):
            self.assertIn(t, types)
        self.assertGreater(self.idx["grams"], 1)

    def test_where_in_matches_the_text(self):
        for frac in (0.1, 0.35, 0.6, 0.9):
            byte = int(len(self.data) * frac)
            w = L.where_in(self.idx, byte)
            before = self.data[:byte]
            last_layer = int(before[before.rfind(b";LAYER:") + 7:].split(b"\n")[0])
            self.assertEqual(w["ly"], last_layer)
            tpos = before.rfind(b";TYPE:")
            if tpos > before.rfind(b";LAYER:"):
                code = before[tpos + 6:].split(b"\n")[0].decode()
                self.assertEqual(L.TYPE_CODES[w["ty"]], code)
            self.assertGreater(w["est"], 0)

    def test_flow_is_plausible(self):
        flows = [s[4] for s in self.idx["segs"] if s[4] > 0]
        self.assertTrue(flows)
        self.assertLess(max(flows), 30, "an Aries can't push 30 mm3/s")
        infill = [s[4] for s in self.idx["segs"] if s[2] == 3 and s[4] > 0 and s[1] > 0]
        outer = [s[4] for s in self.idx["segs"] if s[2] == 0 and s[4] > 0 and s[1] > 0]
        self.assertGreater(sum(infill) / len(infill), sum(outer) / len(outer), "infill runs at higher flow than outer walls")


class AnalysisTests(unittest.TestCase):
    def kinds(self, res, level=None):
        return {f["kind"] for f in res["findings"] if level is None or f["level"] == level}

    def test_healthy_print(self):
        res = L.analyze(print_samples())
        self.assertEqual(self.kinds(res) & {"cooling", "melt", "nozzle_low", "thermistor", "bed_low", "nozzle_swing"}, set())
        self.assertIn("nozzle_ok", self.kinds(res, "ok"))
        self.assertIn("bed_ok", self.kinds(res, "ok"))

    def test_fan_cools_nozzle(self):
        res = L.analyze(print_samples(nozzle=lambda i, s: -7.0 if s["fan"] and i % 3 == 0 else 0.0))
        self.assertIn("cooling", self.kinds(res, "warn"))

    def test_melt_limit(self):
        def noz(i, s):
            s["fan"] = 1.0
            s["fl"] = 11.0 if i % 4 == 0 else 4.0
            return -6.0 if s["fl"] > 10 else 0.0
        res = L.analyze(print_samples(nozzle=noz))
        self.assertIn("melt", self.kinds(res, "warn"))

    def test_loose_thermistor(self):
        res = L.analyze(print_samples(nozzle=lambda i, s: -25.0 if i in (120, 200) else 0.0))
        self.assertIn("thermistor", self.kinds(res, "bad"))
        self.assertEqual(res["findings"][0]["kind"], "thermistor", "bad findings come first")

    def test_glitches_do_not_look_like_other_problems(self):
        res = L.analyze(print_samples(nozzle=lambda i, s: -30.0 if i % 25 == 7 else 0.0))
        self.assertIn("thermistor", self.kinds(res, "bad"))
        self.assertEqual(self.kinds(res, "warn") & {"nozzle_low", "nozzle_swing", "cooling", "melt"}, set())

    def test_cold_bed(self):
        res = L.analyze(print_samples(bed=lambda i, s: -5.0 if i % 4 == 0 else 0.0))
        self.assertIn("bed_low", self.kinds(res, "warn"))

    def test_swinging_nozzle(self):
        res = L.analyze(print_samples(nozzle=lambda i, s: 4.0 * math.sin(i / 3)))
        self.assertIn("nozzle_swing", self.kinds(res, "warn"))

    def test_pace(self):
        idx = L.gcode_index(sliced_gcode(), "table.gcode")
        est = idx["est_seconds"]
        n = 300
        dt = est * 1.4 / n  # real print takes 40% longer than estimated
        res = L.analyze(print_samples(n=n, idx=idx, dt=dt), idx)
        self.assertAlmostEqual(res["metrics"]["pace"], 1.4, delta=0.12)
        self.assertIn("pace", self.kinds(res, "info"))


    def test_bed_never_reaches_target(self):
        res = L.analyze(print_samples(bed=lambda i, s: -9.0))
        self.assertIn("bed_never", self.kinds(res, "bad"))

    def test_self_pause_event(self):
        res = L.analyze(print_samples(), None, [{"kind": "self_pause", "t": 5.0}])
        self.assertIn("self_pause", self.kinds(res, "warn"))


class HealthTestVerdicts(unittest.TestCase):
    def curve(self, tau, target=200, start=22, overshoot=0.0, n=200):
        out = []
        for t in range(n):
            v = target - (target - start) * math.exp(-t / tau)
            v += overshoot * math.exp(-((t - 5 * tau) / (tau / 2)) ** 2)  # bump just after reaching target
            out.append((float(t), v))
        return out

    def test_step_metrics(self):
        m = L.step_metrics(self.curve(20), 200)
        self.assertTrue(m["reached"])
        self.assertAlmostEqual(m["time_to_target"], 20 * math.log(178 / 2), delta=2)
        self.assertGreater(m["rate"], 5)

    def test_slower_than_baseline(self):
        base = L.step_metrics(self.curve(20), 200)
        now = L.step_metrics(self.curve(30), 200)
        kinds = [(f["level"], f["title"]) for f in L.judge_heater("heater", now, base)]
        self.assertTrue(any(level == "warn" and "longer than your first test" in title for level, title in kinds), kinds)
        self.assertEqual(L.judge_heater("heater", base, base)[0]["level"], "ok")

    def test_overshoot(self):
        m = L.step_metrics(self.curve(15, overshoot=14), 200)
        self.assertTrue(any("overshoot" in f["title"] for f in L.judge_heater("heater", m, None)))

    def test_fan_verdicts(self):
        self.assertEqual(L.judge_fan({"dip": 3.0, "recover": 12})[0]["level"], "ok")
        self.assertEqual(L.judge_fan({"dip": 9.0})[0]["level"], "warn")
        self.assertEqual(L.judge_fan({"dip": 15.0})[0]["level"], "bad")
        self.assertEqual(L.judge_fan({"dip": 0.5})[0]["level"], "info")


def aries(pc, status="BUILDING_FROM_SD", move="MOVING", nt=210, bt=60, n=None, b=None):
    """Replies as the real Aries sends them (firmware 1.1.3)."""
    return L.sample_from(f"CMD M105 Received.\r\nT0:{nt if n is None else n} /{nt} B:{bt if b is None else b}/{bt}\r\nok\r\n",
                         f"CMD M119 Received.\r\nEndstop: X-max:0 Y-max:0 Z-max:1\r\nMachineStatus: {status}\r\nMoveMode: {move}\r\n"
                         "Status: S:0 L:0 J:0 F:0\r\nok\r\n", f"CMD M27 Received.\r\nSD printing byte {pc}/100\r\nok\r\n")


class RealPrinterTests(unittest.TestCase):
    """The Aries reports whole percents of the file's lines, never names the file, and hides pauses in MoveMode."""
    @classmethod
    def setUpClass(cls):
        cls.data = sliced_gcode()

    def setUp(self):
        shutil.rmtree(TMP, ignore_errors=True)
        os.makedirs(TMP)
        L.INDEXES.clear()
        self.idx = L.remember_index("table.gcode", self.data)
        self.mon = L.Monitor("127.0.0.1", start=False)
        self.t = L.time.time()

    def feed(self, *a, **k):
        self.t += k.pop("dt", 2)
        s = aries(*a, **k)
        s["t"] = self.t
        self.mon.record(s)
        return s

    def test_idle_reply(self):
        s = L.sample_from("CMD M105 Received.\r\nT0:18 /0 B:18/0\r\nok", "MachineStatus: READY\r\nMoveMode: READY", "SD printing byte 0/100")
        self.assertEqual((s["n"], s["nt"], s["b"], s["bt"], s["s"], s["pc"]), (18, 0, 18, 0, "READY", 0))

    def test_states(self):
        self.assertEqual(aries(40)["s"], "BUILDING_FROM_SD")
        self.assertEqual(aries(40, move="PAUSED")["s"], "PAUSED")
        self.assertEqual(aries(100)["s"], "BUILDING_COMPLETED")
        self.assertEqual(aries(99, nt=0, bt=0)["s"], "BUILDING_COMPLETED")
        self.assertEqual(aries(0, nt=0, bt=0)["s"], "BUILDING_FROM_SD")

    def test_marks_follow_the_lines_it_counts(self):
        rows = self.data.split(b"\n")[:-1]
        for pc in (1, 37, 80, self.idx["last"]):
            before = self.data[:self.idx["marks"][pc]].split(b"\n")[:-1]
            n = sum(b";" not in r for r in before) + 1
            self.assertEqual(n * 100 // len(rows), pc)
            self.assertLess((n - 1) * 100 // len(rows), pc)
        self.assertLess(self.idx["last"], 100)

    def test_cancel_is_not_a_finish(self):
        self.mon.note_started("table.gcode")
        for pc in (60, 61, 62):
            self.feed(pc)
        self.feed(62, nt=0, bt=0)
        self.feed(0, "READY", "READY", nt=0, bt=0)
        self.assertEqual(L.load_json("history.json", [])[0]["outcome"], "cancelled")

    def test_whole_print(self):
        self.feed(0, "READY", "READY", nt=0, bt=0, n=20, b=20)
        self.mon.note_started("table.gcode")
        for pc in range(0, self.idx["last"] + 1):
            for _ in range(3):
                s = self.feed(pc)
            self.assertGreaterEqual(s["d"], self.idx["marks"][pc])
            self.assertLess(s["d"], self.idx["marks"][pc + 1])
        self.assertEqual(s["f"], "table.gcode")
        self.feed(pc, nt=0, bt=0)
        self.feed(pc, nt=0, bt=0)
        hist = L.load_json("history.json", [])
        self.assertEqual([(h["file"], h["outcome"], h["progress"]) for h in hist], [("table.gcode", "completed", 1.0)])

    def test_started_at_the_printer_is_unnamed(self):
        self.feed(0, "READY", "READY", nt=0, bt=0)
        self.feed(0)
        self.assertEqual(self.mon.session["file"], "")
        self.assertIsNone(self.mon.session["index"])

    def test_restarted_helper_remembers_the_file(self):
        self.mon.note_started("table.gcode")
        self.mon = L.Monitor("127.0.0.1", start=False)
        self.feed(30)
        self.assertEqual(self.mon.session["file"], "table.gcode")

    def test_cancel_and_runout(self):
        for pc in (10, 11, 12):
            self.feed(pc)
        self.feed(12, move="PAUSED")
        self.assertTrue(any(e["kind"] == "self_pause" for e in self.mon.events))
        self.feed(0, "READY", "READY", nt=0, bt=0)
        h = L.load_json("history.json", [])[0]
        self.assertEqual((h["outcome"], h["progress"]), ("cancelled", 0.12))

    def at(self, pc, x, y, z, **k):
        self.t += 2
        s = aries(pc, **k)
        s.update(L.parse_position(f"CMD M114 Received.\r\nX:{x} Y:{y} Z:{z} A:0 B:0\r\nok"), t=self.t)
        self.mon.record(s)
        return s

    def events(self):
        return [e["kind"] for e in self.mon.events]

    def test_position_replies(self):
        self.assertEqual(L.parse_position("X:94.9971 Y:94.9971 Z:216.6 A:0 B:0"), {"x": 95.0, "y": 95.0, "z0": 216.6})
        self.assertEqual(L.parse_position("X:0 Y:0 Z:0 A:0 B:0"), {})
        self.assertEqual(L.parse_position("X:10 Y:10 Z:10 A:5 B:0"), {})
        self.assertEqual(L.parse_position(""), {})

    def test_height_gives_the_exact_layer(self):
        self.mon.note_started("table.gcode")
        i = next(i for i, L_ in enumerate(self.idx["layers"]) if L_[0] > self.idx["marks"][40])
        layer = self.idx["layers"][i]
        s = self.at(40, 5, 5, layer[2])
        self.assertEqual((s["ly"], s["ap"]), (layer[1], 0))
        s = self.at(40, 5, 5, self.idx["layers"][-1][2])  # a height that can't be right at 40%
        self.assertEqual(s["ap"], 1)

    def test_air_print_is_caught(self):
        self.at(0, -90, -90, 5, n=100)
        for i in range(6):
            self.at(0, -90 + 15 * i, -96, 5)
        self.assertEqual(self.events().count("air"), 1)

    def test_normal_start_is_not_air(self):
        for z in (200, 150, 80, 5):
            self.at(0, -90, -90, z)
        for i in range(6):
            self.at(0, -90 + 15 * i, -96, 0.3)
        for i in range(6):
            self.at(20, -90 + 15 * i, 10, 5.2)
        self.assertNotIn("air", self.events())

    def test_stopped_head(self):
        for _ in range(60):
            self.at(0, -90, -90, 0.3, n=100)  # heating: standing still is fine
        for i in range(5):
            self.at(1, i, 0, 0.3)
        self.assertNotIn("head_still", self.events())
        for _ in range(60):
            self.at(1, 4, 0, 0.3)
        self.assertEqual(self.events().count("head_still"), 1)

    def test_slow_percent_is_not_a_stall(self):
        self.mon.note_started("table.gcode")
        for _ in range(140):
            self.feed(50)
        self.assertFalse(any(e["kind"] == "stall" for e in self.mon.events))
        for _ in range(2000):
            self.feed(50)
        self.assertEqual(sum(e["kind"] == "stall" for e in self.mon.events), 1)


class BedWarmupTests(unittest.TestCase):
    def kinds(self, temps):
        samples = [{"t": 1000.0 + 2 * i, "s": "BUILDING_FROM_SD", "n": 20.0, "nt": 0.0, "b": float(round(b)), "bt": 60.0} for i, b in enumerate(temps)]
        return [f["kind"] for f in L.analyze(samples)["findings"]]

    def test_no_alarm_at_any_point_of_a_slow_warmup(self):
        warm = [min(60.0, 18 + 0.1 * 2 * i) for i in range(300)]  # 6 C a minute, then holding
        for n in range(5, len(warm), 5):
            self.assertNotIn("bed_never", self.kinds(warm[:n]), n)
        crawl = [18 + 0.012 * 2 * i for i in range(1500)]  # slow but still climbing
        self.assertNotIn("bed_never", self.kinds(crawl))

    def test_plateau_below_target_is_flagged(self):
        self.assertIn("bed_never", self.kinds([min(50.0, 18 + 0.2 * i) for i in range(300)]))


class SessionTests(unittest.TestCase):
    def setUp(self):
        shutil.rmtree(TMP, ignore_errors=True)
        os.makedirs(TMP)

    def feed(self, mon, states, size=1000, name="part.gcode"):
        t = 5000.0
        d = 0
        for st in states:
            t += 2
            if st == "BUILDING_FROM_SD":
                d = min(size, d + 50)
            mon.record({"t": t, "n": 210.0, "nt": 210.0, "b": 60.0, "bt": 60.0, "s": st, "f": name if st != "READY" else "", "d": d, "T": size})

    def test_completed_print_goes_to_history(self):
        mon = L.Monitor("127.0.0.1", start=False)
        self.feed(mon, ["READY"] * 3 + ["BUILDING_FROM_SD"] * 20 + ["BUILDING_COMPLETED"])
        hist = L.load_json("history.json", [])
        self.assertEqual(len(hist), 1)
        self.assertEqual(hist[0]["outcome"], "completed")
        self.assertEqual(hist[0]["file"], "part.gcode")
        self.assertTrue(os.path.exists(os.path.join(TMP, hist[0]["log"])))
        self.assertTrue(any(e["kind"] == "done" for e in mon.events))

    def test_cancel_and_self_pause(self):
        mon = L.Monitor("127.0.0.1", start=False)
        self.feed(mon, ["BUILDING_FROM_SD"] * 6 + ["PAUSED"] * 3 + ["BUILDING_FROM_SD"] * 4 + ["READY"])
        hist = L.load_json("history.json", [])
        self.assertEqual(hist[0]["outcome"], "cancelled")
        self.assertLess(hist[0]["progress"], 1)
        self.assertTrue(any(e["kind"] == "self_pause" for e in hist[0]["events"]))

    def test_commanded_pause_is_not_flagged(self):
        mon = L.Monitor("127.0.0.1", start=False)
        mon.commanded_pause = 10 ** 10  # "just now", whatever the clock says
        self.feed(mon, ["BUILDING_FROM_SD"] * 6 + ["PAUSED"] * 3 + ["BUILDING_FROM_SD"] * 4)
        self.assertFalse(any(e["kind"] == "self_pause" for e in mon.events))

    def test_stall(self):
        mon = L.Monitor("127.0.0.1", start=False)
        t = 0.0
        for i in range(100):
            t += 2
            mon.record({"t": t, "n": 210.0, "nt": 210.0, "b": 60.0, "bt": 60.0, "s": "BUILDING_FROM_SD", "f": "x.gcode", "d": 500 if i > 10 else i * 40, "T": 1000})
        self.assertEqual(sum(1 for e in mon.events if e["kind"] == "stall"), 1)

    def test_ambient_and_upkeep(self):
        mon = L.Monitor("127.0.0.1", start=False)
        mon.record({"t": 1.0, "n": 19.0, "nt": 0.0, "b": 18.0, "bt": 0.0, "s": "READY", "f": ""})
        self.assertEqual(mon.ambient, 18.0)
        L.upkeep_update({"spool": {"grams": 1000, "material": "PLA"}})
        hist = [{"id": "a", "end": 10 ** 10, "seconds": 7200, "outcome": "completed", "grams_used": 40.0, "pace": 1.1},
                {"id": "b", "end": 10 ** 10, "seconds": 3600, "outcome": "completed", "grams_used": 10.0, "pace": 1.3}]
        L.save_json("history.json", hist)
        up = L.upkeep_view()
        self.assertEqual(up["spool"]["left"], 950.0)
        self.assertEqual(up["hours"], 3.0)
        self.assertAlmostEqual(up["pace"], 1.2)
        self.assertTrue(next(i for i in up["items"] if i["id"] == "plate")["due"] is False)
        up = L.upkeep_update({"done": "plate"})
        self.assertEqual(next(i for i in up["items"] if i["id"] == "plate")["since"], 0)


if __name__ == "__main__":
    random.seed(4)
    try:
        unittest.main(verbosity=1)
    finally:
        shutil.rmtree(TMP, ignore_errors=True)
