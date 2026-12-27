"""CPU DataWall coverage. Uses Rich in memory and never creates a window."""

import io
import time
import unittest

from rich.cells import cell_len
from rich.console import Console

from cpuwatch import CpuState
import cpuwatch_render as wall
from gpuwatch_gui import map_process_lines
from test_cpuwatch import row, snapshot


def lines(obj, width):
    console = Console(file=io.StringIO(), width=width, height=10000, color_system="truecolor")
    return console.render_lines(obj, console.options, pad=False)


def text(obj, width=200):
    return "\n".join("".join(s.text for s in line) for line in lines(obj, width))


class SensorTests(unittest.TestCase):
    def test_intel_and_amd_groups_at_representative_widths(self):
        for n, split in ((8, 8), (14, 6), (16, 16), (20, 16), (32, 16)):
            for width in (125, 190, 260):
                labels = ("P", "E") if n in (14, 20) else ("L3-0", "L3-1")
                system = {"lps": [dict(group=0, index=i, busy=60, parked=False, actual_mhz=5299,
                                       label=labels[i >= split]) for i in reversed(range(n))]}
                strip = wall.topology_lines(system, width)
                self.assertLessEqual(len(strip), 4)
                self.assertTrue(all(line.cell_len <= width - 4 for line in strip))
                flat = " ".join(t.plain for t in strip)
                self.assertIn(labels[0], flat)
                if split < n:
                    self.assertIn(labels[1], flat)
                self.assertEqual(flat.count("@5.3"), n if width >= 180 else 0)
                self.assertEqual(flat.count(":"), n)
                self.assertLess(flat.index("02:"), flat.index("07:"))

    def test_parked_missing_and_zero_distinct(self):
        system = {"lps": [dict(group=0, index=i, label="P", busy=b, parked=p)
                          for i, (b, p) in enumerate(((None, True), (None, False), (0, False)))]}
        self.assertRegex(wall.topology_lines(system, 190)[0].plain, r"00:\s*P\s+01:\s*-\s+02:\s*0")

    def test_multi_group_uses_group_not_just_index(self):
        system = {"lps": [dict(group=i, index=1, label="L3-0", busy=70) for i in (0, 1)]}
        strip = wall.topology_lines(system, 190)
        self.assertTrue(strip[0].plain.startswith("g0"))
        self.assertTrue(strip[1].plain.startswith("g1"))

    def test_four_columns_real_units_no_fabricated_package_or_gpu(self):
        state = CpuState(snapshot(system={"utility": 128.25, "acpi_temp": 27.5, "actual_mhz": 5400}))
        result = text(wall.render_sensors(state, 200))
        for label in ("CPU & CLOCKS", "SCHEDULER & KERNEL", "MEMORY & COMMIT", "DISK & NETWORK",
                      "128.2%", "27.5 C", "5,400 MHz"):
            self.assertIn(label, result)
        self.assertRegex(result, r"CPU package\s+-")
        self.assertNotIn("GPU ", result)
        self.assertNotIn("None", result)

    def test_gpu_summary_not_a_full_sample(self):
        state = CpuState(snapshot(gpu=dict(util=15, used=2**30, total=16 * 2**30, temp=44, power=63)))
        self.assertRegex(text(wall.render_sensors(state, 200)), r"GPU\s+15%\s+1.0 / 16.0 GiB\s+44 C\s+63 W")

    def test_ram_composition_and_fallback(self):
        system = dict(total=100, standby=30, in_use=43, modified=7, free=20, available=50, used=50)
        bar = wall.ram_bar(system, 200).plain
        self.assertIn("In use", bar)
        self.assertTrue(all(g in bar for g in "█▓▒░"))
        system["in_use"] = None
        simple = wall.ram_bar(system, 200).plain
        self.assertIn("Available", simple)
        self.assertNotIn("Standby", simple)
        self.assertEqual(wall.ram_bar({}, 120).plain.strip(), "RAM  -")

    def test_raw_verbatim_and_no_selectable_numeric_telemetry(self):
        packet = snapshot([row(586)], system={"raw": ("586 [value] counter",),
                                              "diagnostics": ("missing counter",)})
        data = lines(wall.render(CpuState(packet, raw=True), 190), 190)
        self.assertEqual(map_process_lines(data, packet["rows"]), {})
        self.assertIn("586 [value] counter", text(wall.raw_sensors(CpuState(packet))))
        self.assertIn("missing counter", text(wall.raw_sensors(CpuState(packet))))

    def test_no_driver_status(self):
        panel = text(wall.unavailable("Driver not installed"))
        for token in ("NVIDIA monitoring unavailable", "Driver not installed", "Press r", "Press 2"):
            self.assertIn(token, panel)


class ProcessTableTests(unittest.TestCase):
    def test_widths_and_wide_characters_have_no_spill(self):
        sample = row(824, created=time.time() - 457)
        sample["e"].update(name="計算" * 16 + "😀.exe", description="测试" * 180 + "\n826 something")
        for width in (35, 72, 100, 123, 150, 170, 190, 260):
            rendered = lines(wall.ProcessTable([sample]), width)
            self.assertEqual(len(rendered), 2)
            self.assertEqual(map_process_lines(rendered, [sample]), {2: (824, sample["created"])})
            for line in rendered:
                self.assertLessEqual(cell_len("".join(segment.text for segment in line)), width)

    def test_detail_wrapped_identity_keeps_integer_precision(self):
        stamp = 134100001112223332
        r = row(200, filetime=stamp, mem=2**30, kernel=1.2, cpu=2.2)
        r["e"]["cmdline"] = ("app.exe", "work 測試 " * 100)
        rendered = lines(wall.ProcessTable([r], detail=True), 260)
        mapping = map_process_lines(rendered, [r])
        self.assertGreater(len(mapping), 5)
        self.assertEqual(set(mapping.values()), {(200, stamp)})
        self.assertEqual(set(mapping), set(range(2, len(rendered) + 1)))

    def test_columns_distinguish_working_set_commit_and_transfer_rates(self):
        r = row(5521, mem=2**30, ws=2**31, commit=2**32, cpu=12.5, kernel=3.25, eco="Enabled",
                priority=32, io=3421, read=3210, write=211)
        result = text(wall.ProcessTable([r], detail=True), 260)
        for label in ("Mem", "WS", "Commit", "Read/s", "Write/s", "I/O/s", "Hard/s",
                      "1.0G", "2.0G", "4.0G", "Norm+E"):
            self.assertIn(label, result)
        self.assertNotIn("Disk/s", result)

    def test_six_hundred_independent_rows(self):
        rows = [row(500 + i, created=time.time()) for i in range(600)]
        table = lines(wall.ProcessTable(rows), 190)
        self.assertEqual(len(table), 601)
        self.assertEqual(len(set(map_process_lines(table, rows).values())), 600)

    def test_summary_escapes_control_characters(self):
        r = row(321, created=time.time())
        r["e"]["description"] = "\r\ninjected\x1b[2J"
        self.assertNotIn("\x1b", text(wall.ProcessTable([r])))
