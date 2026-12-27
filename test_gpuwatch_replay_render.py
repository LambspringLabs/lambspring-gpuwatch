"""Instant Replay renderer unit tests. Pure synthetic dicts, no SQLite or Tk window."""

import ast
import importlib.util
import io
import math
from pathlib import Path
import sys
import unittest
from unittest import mock

from rich.cells import cell_len
from rich.console import Console

import gpuwatch_replay_render as rr
from gpuwatch_shared import MiB


GiB = 1024 ** 3


def render_lines(obj, width=190):
    console = Console(file=io.StringIO(), width=width, height=10000, color_system="truecolor", force_terminal=True)
    return console.render_lines(obj, console.options, pad=False)


def render_text(obj, width=190):
    return "\n".join("".join(seg.text for seg in line) for line in render_lines(obj, width))


def assert_no_live_process_meta(test_case, lines):
    """Critical safety invariant: replay walls must NEVER carry live gpuwatch_process metadata."""
    for line_no, segs in enumerate(lines, 1):
        for seg in segs:
            if seg.style is not None:
                test_case.assertNotIn(
                    "gpuwatch_process",
                    seg.style.meta,
                    f"Line {line_no} leaked live gpuwatch_process metadata",
                )


def assert_fits_width(test_case, lines, width):
    for line_no, segs in enumerate(lines, 1):
        line_txt = "".join(seg.text for seg in segs)
        test_case.assertLessEqual(
            cell_len(line_txt),
            width,
            f"Line {line_no} exceeded width {width}: {line_txt!r}",
        )


def make_process(pid, *, created=134100001112223330, name="worker.exe", exe=r"C:\Tools\worker.exe",
                 cmdline=None, stack=None, description=None, cpu=5.0, kernel=1.0, mem=256 * MiB,
                 ws=300 * MiB, commit=400 * MiB, vram=None, vram_shared=None, gpu=None,
                 threads=8, handles=250, io_bps=2 * MiB, read_bps=1 * MiB, write_bps=1 * MiB,
                 priority=32, eco=None, exited=False):
    row = {
        "pid": pid,
        "created": created,
        "name": name,
        "exe": exe,
        "cmdline": cmdline if cmdline is not None else [name, "--run"],
        "stack": stack if stack is not None else ["Python"],
        "description": description if description is not None else f"{name} work",
        "cpu": cpu,
        "kernel": kernel,
        "mem": mem,
        "ws": ws,
        "commit": commit,
        "threads": threads,
        "handles": handles,
        "io": io_bps,
        "read": read_bps,
        "write": write_bps,
        "priority": priority,
        "eco": eco,
        "exited": exited,
    }
    if vram is not None:
        row["vram"] = vram
    if vram_shared is not None:
        row["vram_shared"] = vram_shared
    if gpu is not None:
        row["gpu"] = gpu
    return row


def make_frame(ts=1766700000.0, *, tier="1s", with_gpu=True, processes=None, exited=None,
               spike_score=0.0, spike_reasons=None, tab="cpu"):
    system = {
        "utility": 96.0,
        "busy": 88.0,
        "actual_mhz": 5450.0,
        "queue": 11,
        "context_s": 148000,
        "used": 15.7 * GiB,
        "total": 64.0 * GiB,
        "commit": 22.4 * GiB,
        "commit_limit": 72.0 * GiB,
        "standby": 18.2 * GiB,
        "page_reads_s": 420,
        "nonpaged": 1.1 * GiB,
        "read_bps": 410 * MiB,
        "write_bps": 195 * MiB,
        "latency_ms": 86.2,
        "busiest_disk": "C:",
        "active_pct": 94.0,
        "rx_bps": 42 * MiB,
        "tx_bps": 8 * MiB,
    }
    gpu = (
        {
            "name": "NVIDIA GeForce RTX 5090",
            "util": 92.0,
            "used": 21.4 * GiB,
            "total": 32.0 * GiB,
            "copy": 64.0,
            "temp": 74.0,
            "power": 445.0,
        }
        if with_gpu
        else None
    )
    meta = {
        "host": "workstation-a" if with_gpu else "workstation-b",
        "cpu": "AMD Ryzen 9 9950X" if with_gpu else "AMD Ryzen 9 7950X",
        "gpu": "RTX 5090" if with_gpu else None,
    }
    if processes is None:
        processes = [
            make_process(
                4200,
                created=134100001112223332,
                name="python.exe",
                exe=r"C:\venv\Scripts\python.exe",
                cmdline=["python.exe", "train.py", "--batch", "64"],
                stack=["PyTorch-CUDA", "CUDA"],
                description="python train.py --batch 64",
                cpu=74.2,
                mem=8 * GiB,
                vram=14 * GiB if with_gpu else None,
                vram_shared=512 * MiB if with_gpu else None,
                gpu=88.0 if with_gpu else None,
                handles=1840,
                io_bps=220 * MiB,
            ),
            make_process(
                810,
                created=134100001112220001,
                name="UnrealEditor.exe",
                exe=r"C:\UE\UnrealEditor.exe",
                cmdline=["UnrealEditor.exe", "DemoProject.uproject"],
                stack=["Unreal", "D3D12"],
                description="Unreal Editor DemoProject.uproject",
                cpu=18.5,
                mem=6 * GiB,
                vram=5 * GiB if with_gpu else None,
                gpu=12.0 if with_gpu else None,
                handles=4200,
                io_bps=45 * MiB,
                eco="Enabled",
            ),
        ]
    return {
        "ts": ts,
        "tier": tier,
        "tab": tab,
        "meta": meta,
        "system": system,
        "gpu": gpu,
        "spike_score": spike_score,
        "spike_reasons": spike_reasons or [],
        "processes": processes,
        "exited": exited if exited is not None else [
            make_process(
                9910,
                created=134100001112229999,
                name="cl.exe",
                exe=r"C:\MSVC\cl.exe",
                description="MSVC compiler pass",
                cpu=0.0,
                mem=320 * MiB,
                handles=95,
            )
        ],
    }


def make_diff(t1=1766699990.0, t2=1766700000.0, *, with_gpu=True):
    before_sys = {
        "utility": 22.0,
        "busy": 18.0,
        "actual_mhz": 4800.0,
        "queue": 1,
        "context_s": 32000,
        "used": 9.2 * GiB,
        "total": 64.0 * GiB,
        "commit": 14.0 * GiB,
        "commit_limit": 72.0 * GiB,
        "standby": 24.5 * GiB,
        "page_reads_s": 12,
        "nonpaged": 0.9 * GiB,
        "read_bps": 4 * MiB,
        "write_bps": 2 * MiB,
        "latency_ms": 0.4,
        "busiest_disk": "C:",
        "active_pct": 3.0,
        "rx_bps": 2 * MiB,
        "tx_bps": 1 * MiB,
    }
    before_gpu = (
        {
            "util": 8.0,
            "used": 4.2 * GiB,
            "total": 32.0 * GiB,
            "copy": 2.0,
            "temp": 42.0,
            "power": 65.0,
        }
        if with_gpu
        else None
    )
    after_frame = make_frame(t2, with_gpu=with_gpu)
    changes = [
        {
            "status": "spawned",
            "pid": 4200,
            "created": 134100001112223332,
            "name": "python.exe",
            "exe": r"C:\venv\Scripts\python.exe",
            "stack": ["PyTorch-CUDA", "CUDA"],
            "description": "python train.py --batch 64",
            "score": 98.5,
            "d_cpu": 74.2,
            "d_ram": 6.5 * GiB,
            "d_vram": 14.0 * GiB if with_gpu else None,
            "d_io": 215 * MiB,
            "d_handles": 1400,
            "cpu": 74.2,
            "ram": 8.0 * GiB,
            "vram": 14.0 * GiB if with_gpu else None,
        },
        {
            "status": "changed",
            "pid": 810,
            "created": 134100001112220001,
            "name": "UnrealEditor.exe",
            "description": "Unreal Editor DemoProject.uproject",
            "score": 32.0,
            "d_cpu": 12.0,
            "d_ram": 512 * MiB,
            "d_vram": -256 * MiB if with_gpu else None,
            "d_io": 30 * MiB,
            "d_handles": 180,
            "cpu": 18.5,
            "ram": 6.0 * GiB,
            "vram": 5.0 * GiB if with_gpu else None,
        },
        {
            "status": "exited",
            "pid": 9910,
            "created": 134100001112229999,
            "name": "cl.exe",
            "description": "MSVC compiler pass",
            "score": 25.0,
            "d_cpu": -45.0,
            "d_ram": -320 * MiB,
            "d_vram": None,
            "d_io": -15 * MiB,
            "d_handles": -95,
            "before": {"mem": 320 * MiB},
        },
    ]
    return {
        "t1": t1,
        "t2": t2,
        "dt": t2 - t1,
        "before": {"ts": t1, "system": before_sys, "gpu": before_gpu},
        "after": {"ts": t2, "system": after_frame["system"], "gpu": after_frame["gpu"]},
        "spawned_count": 1,
        "exited_count": 1,
        "changes": changes,
    }


def make_mixed_timeline(base_ts=1766690000.0):
    """Mixed 10s rollups + gap + 1s high-res frames including spikes."""
    items = []
    # 30 rollup buckets (10s apart)
    for i in range(30):
        items.append({
            "ts": base_ts + i * 10.0,
            "tier": "10s",
            "cpu": 15.0 + (i % 5) * 4.0,
            "gpu": 10.0 + (i % 3) * 5.0,
            "spike_score": 0.0,
            "gap_before": False,
        })
    # Gap after sleep/pause, then 60 high-res 1s frames
    start_hr = base_ts + 420.0
    for j in range(60):
        is_spike = j in (25, 48)
        items.append({
            "ts": start_hr + j,
            "tier": "1s",
            "cpu": 96.0 if is_spike else 20.0 + (j % 12) * 3.0,
            "gpu": 92.0 if is_spike else 12.0 + (j % 8) * 2.0,
            "spike_score": 2.4 if j == 48 else (1.3 if j == 25 else 0.0),
            "spike_reasons": ["CPU", "DISK", "VRAM"] if j == 48 else (["CPU"] if j == 25 else []),
            "gap_before": j == 0,
        })
    return items


class ImportAndHygieneTests(unittest.TestCase):
    def test_decoupled_from_gpuwatch_history(self):
        src_path = Path(__file__).with_name("gpuwatch_replay_render.py")
        tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split(".")[0])
        self.assertNotIn("gpuwatch_history", imported)
        self.assertNotIn("sqlite3", imported)
        spec = importlib.util.spec_from_file_location("replay_render_isolated", src_path)
        module = importlib.util.module_from_spec(spec)
        with mock.patch.dict(sys.modules, {"gpuwatch_history": None, "sqlite3": None}):
            spec.loader.exec_module(module)
        self.assertTrue(hasattr(module, "render_replay"))

    def test_no_em_dashes_in_source_or_tests(self):
        root = Path(__file__).parent
        for fname in ("gpuwatch_replay_render.py", "test_gpuwatch_replay_render.py", "cpuwatch_render.py"):
            content = (root / fname).read_text(encoding="utf-8")
            self.assertNotIn("\u2014", content, f"Found em dash in {fname}")


class TimelineAndHeaderTests(unittest.TestCase):
    def test_empty_history_renders_cleanly(self):
        state = rr.ReplayViewState(
            frame=None,
            diff=None,
            timeline=[],
            cursor=-1,
            stats={"host": "workstation-a", "frames": 0, "rollups": 0, "db_bytes": 65536, "mode": ":memory:"},
        )
        for width in (120, 190, 260):
            rendered = render_lines(rr.render_replay(state, width, desktop=True), width)
            assert_fits_width(self, rendered, width)
            assert_no_live_process_meta(self, rendered)
            txt = "\n".join("".join(s.text for s in line) for line in rendered)
            self.assertIn("REPLAY", txt)
            self.assertIn("READ-ONLY HISTORY", txt)
            self.assertIn("No recorded timeline frames yet", txt)
            self.assertIn("No historical processes", txt)

    def test_single_frame_renders_without_baseline(self):
        t0 = 1766700000.0
        frame = make_frame(t0, with_gpu=True)
        tl = [{"ts": t0, "tier": "1s", "cpu": 42.0, "gpu": 30.0, "spike_score": 0.0}]
        state = rr.ReplayViewState(
            frame=frame,
            diff=None,
            timeline=tl,
            cursor=0,
            live_ts=t0,
            stats={"frames": 1, "rollups": 0, "db_bytes": 128 * 1024, "mode": ":memory:"},
        )
        rendered = render_lines(rr.render_replay(state, 190, desktop=True), 190)
        assert_fits_width(self, rendered, 190)
        assert_no_live_process_meta(self, rendered)
        txt = "\n".join("".join(s.text for s in line) for line in rendered)
        self.assertIn("1s HIGH-RES", txt)
        self.assertIn("[CPU]", txt)
        self.assertIn("LIVE", txt)
        self.assertIn("1 frame", txt)
        self.assertIn("sensors at", txt)
        self.assertIn("▼", txt)
        self.assertNotIn("▲", txt)
        self.assertNotIn("◆", txt)

    def test_mixed_timeline_markers_gaps_anchor_and_rollup_tier(self):
        tl = make_mixed_timeline()
        # Cursor on a 10s rollup, anchor pinned on index 10, spikes at 55 & 78, gap at 30.
        cur_idx = 18
        anchor_idx = 5
        frame = make_frame(tl[cur_idx]["ts"], tier="10s", with_gpu=True)
        state = rr.ReplayViewState(
            frame=frame,
            diff=make_diff(tl[anchor_idx]["ts"], tl[cur_idx]["ts"], with_gpu=True),
            timeline=tl,
            cursor=cur_idx,
            anchor=anchor_idx,
            live_ts=tl[-1]["ts"],
            zoom="all",
            stats={"frames": 1420, "rollups": 180, "db_bytes": int(4.8 * MiB), "mode": "WAL"},
            status_note="Exported clip to C:\\temp\\spike.sqlite",
        )
        rendered = render_lines(rr.render_replay(state, 190, desktop=True), 190)
        assert_fits_width(self, rendered, 190)
        assert_no_live_process_meta(self, rendered)
        txt = "\n".join("".join(s.text for s in line) for line in rendered)
        self.assertIn("10s ROLLUP", txt)
        self.assertIn("ALL 6h", txt)
        self.assertIn("1,420 frames + 180 rollups", txt)
        self.assertIn("WAL", txt)
        self.assertIn("2 spikes", txt)
        self.assertIn("▲", txt)
        self.assertIn("◆", txt)
        self.assertIn("▼", txt)
        self.assertIn("·", txt)
        self.assertIn("Exported clip", txt)

    def test_downsampling_2500_frames_preserves_markers_and_fits_width(self):
        base = 1766690000.0
        tl = [
            {
                "ts": base + i,
                "tier": "10s" if i < 1500 else "1s",
                "cpu": 95.0 if i == 2100 else (20.0 + (i % 40)),
                "spike_score": 2.8 if i == 2100 else (1.4 if i == 900 else 0.0),
                "spike_reasons": ["CPU", "DISK", "VRAM"] if i == 2100 else [],
                "gap_before": i == 1500,
            }
            for i in range(2500)
        ]
        state = rr.ReplayViewState(
            frame=make_frame(tl[2100]["ts"], tier="1s", spike_score=2.8, spike_reasons=["CPU", "DISK", "VRAM"]),
            timeline=tl,
            cursor=2100,
            anchor=400,
            live_ts=tl[-1]["ts"],
            zoom="high_res",
            recording_active=False,
        )
        for width in (120, 190, 260):
            panel = rr.render_timeline(state, width)
            rendered = render_lines(panel, width)
            assert_fits_width(self, rendered, width)
            # Rounded panel = top border + 3 content rows + bottom border = 5 lines (zero wrapping!).
            self.assertEqual(len(rendered), 5, f"Timeline wrapped at width {width}")
            txt = "\n".join("".join(s.text for s in line) for line in rendered)
            self.assertIn("▼", txt)
            self.assertIn("◆", txt)
            self.assertIn("▲", txt)
            self.assertIn("·", txt)
            self.assertIn("SPIKE: CPU, DISK, VRAM", txt)

        hdr_txt = render_text(rr.render_replay_header(state, 190), 190)
        self.assertIn("30m 1s", hdr_txt)
        self.assertIn("CLIP", hdr_txt)


class HostAndWidthRenderingTests(unittest.TestCase):
    def test_nvidia_vs_non_nvidia_host_rendering(self):
        tl = make_mixed_timeline()
        # Non-NVIDIA host (e.g. workstation-b): all GPU fields None.
        no_gpu_frame = make_frame(tl[-1]["ts"], with_gpu=False)
        no_gpu_diff = make_diff(tl[-11]["ts"], tl[-1]["ts"], with_gpu=False)
        no_gpu_state = rr.ReplayViewState(
            frame=no_gpu_frame, diff=no_gpu_diff, timeline=tl, cursor=len(tl) - 1, live_ts=tl[-1]["ts"],
        )
        no_gpu_lines = render_lines(rr.render_replay(no_gpu_state, 190, desktop=True), 190)
        assert_fits_width(self, no_gpu_lines, 190)
        assert_no_live_process_meta(self, no_gpu_lines)
        no_gpu_txt = "\n".join("".join(s.text for s in line) for line in no_gpu_lines)
        self.assertIn("GPU unavailable", no_gpu_txt)
        self.assertIn("22% -> 96% (+74%)", no_gpu_txt)
        self.assertIn("0.4 -> 86.2 ms", no_gpu_txt)
        self.assertIn("9.2 -> 15.7G (+6.5G)", no_gpu_txt)
        self.assertNotIn("ΔVRAM", no_gpu_txt)
        self.assertNotIn("ShVRAM", no_gpu_txt)
        self.assertNotIn("None", no_gpu_txt)

        # NVIDIA host (workstation-a): GPU sensors + VRAM/GPU columns appear.
        gpu_frame = make_frame(tl[-1]["ts"], with_gpu=True)
        gpu_diff = make_diff(tl[-11]["ts"], tl[-1]["ts"], with_gpu=True)
        gpu_state = rr.ReplayViewState(
            frame=gpu_frame, diff=gpu_diff, timeline=tl, cursor=len(tl) - 1, live_ts=tl[-1]["ts"],
        )
        gpu_lines = render_lines(rr.render_replay(gpu_state, 190, desktop=True), 190)
        assert_fits_width(self, gpu_lines, 190)
        assert_no_live_process_meta(self, gpu_lines)
        gpu_txt = "\n".join("".join(s.text for s in line) for line in gpu_lines)
        self.assertNotIn("GPU unavailable", gpu_txt)
        self.assertIn("GPU util", gpu_txt)
        self.assertIn("8% -> 92% (+84%)", gpu_txt)
        self.assertIn("4.2 -> 21.4G (+17.2G)", gpu_txt)
        self.assertIn("ΔVRAM", gpu_txt)
        self.assertIn("ShVRAM", gpu_txt)
        self.assertIn("[EXITED]", gpu_txt)

    def test_widths_120_190_260_unicode_and_control_char_safety(self):
        tl = make_mixed_timeline()
        uni_proc = make_process(
            7777,
            created=134100001112227777,
            name="計算エンジン🚀" * 4 + ".exe",
            exe=r"C:\日本語\計算エンジン.exe",
            cmdline=["計算エンジン.exe", "--arg", "測試データ" * 30],
            stack=["PyTorch-CUDA", "CUDA"],
            description="\r\n測試データ" * 40 + "\x1b[31mINJECT",
            cpu=88.5,
            mem=4 * GiB,
            vram=10 * GiB,
            gpu=91.0,
        )
        frame = make_frame(tl[-1]["ts"], with_gpu=True, processes=[uni_proc])
        diff = make_diff(tl[-11]["ts"], tl[-1]["ts"], with_gpu=True)
        diff["changes"][0]["name"] = uni_proc["name"]
        diff["changes"][0]["description"] = uni_proc["description"]

        for width, detail in ((120, False), (190, False), (260, True)):
            state = rr.ReplayViewState(
                frame=frame,
                diff=diff,
                timeline=tl,
                cursor=len(tl) - 1,
                live_ts=tl[-1]["ts"],
                detail=detail,
                status_note="No spikes yet\x1b[2J",
            )
            rendered = render_lines(rr.render_replay(state, width, desktop=(width != 120), height=42), width)
            assert_fits_width(self, rendered, width)
            assert_no_live_process_meta(self, rendered)
            txt = "\n".join("".join(s.text for s in line) for line in rendered)
            self.assertNotIn("\x1b", txt)
            self.assertIn("h live", txt)
            self.assertIn("export .sqlite", txt)

    def test_non_finite_values_do_not_crash(self):
        frame = make_frame(with_gpu=True)
        frame["system"]["utility"] = float("nan")
        frame["system"]["latency_ms"] = float("inf")
        frame["gpu"]["power"] = float("-inf")
        frame["processes"][0]["cpu"] = float("nan")
        frame["processes"][0]["mem"] = float("inf")
        state = rr.ReplayViewState(
            frame=frame,
            timeline=[{"ts": frame["ts"], "cpu": float("nan"), "spike_score": float("nan")}],
            cursor=0,
        )
        rendered = render_lines(rr.render_replay(state, 190, desktop=True), 190)
        assert_fits_width(self, rendered, 190)
        assert_no_live_process_meta(self, rendered)
        txt = "\n".join("".join(s.text for s in line) for line in rendered)
        self.assertNotIn("nan", txt.lower())
        self.assertNotIn("inf", txt.lower())


class FilterSortAndMappingTests(unittest.TestCase):
    def setUp(self):
        self.rows = [
            make_process(
                300, created=1001, name="alpha.exe", exe=r"C:\Apps\alpha.exe",
                cmdline=["alpha.exe", "--mode=fast"], stack=["CUDA", "PyTorch-CUDA"],
                description="Alpha trainer", cpu=12.0, mem=4 * GiB, vram=12 * GiB,
                io_bps=10 * MiB, handles=300,
            ),
            make_process(
                100, created=1002, name="zeta.exe", exe=r"D:\Build\zeta.exe",
                cmdline=["zeta.exe", "compile.cpp"], stack=[".NET"],
                description="Zeta compiler", cpu=85.0, mem=1 * GiB, vram=None,
                io_bps=250 * MiB, handles=9500,
            ),
            make_process(
                200, created=1003, name="Beta.exe", exe=r"C:\Net\Beta.exe",
                cmdline=["Beta.exe", "--serve"], stack=["Node/V8"],
                description="Beta web server", cpu=5.0, mem=9 * GiB, vram=2 * GiB,
                io_bps=50 * MiB, handles=1200,
            ),
        ]

    def test_filter_matches_pid_name_path_cmdline_stack_and_description(self):
        self.assertEqual(len(rr.filter_replay_processes(self.rows, "")), 3)
        self.assertEqual([r["pid"] for r in rr.filter_replay_processes(self.rows, "300")], [300])
        self.assertEqual([r["pid"] for r in rr.filter_replay_processes(self.rows, "beta")], [200])
        self.assertEqual([r["pid"] for r in rr.filter_replay_processes(self.rows, r"d:\build")], [100])
        self.assertEqual([r["pid"] for r in rr.filter_replay_processes(self.rows, "--mode=fast")], [300])
        self.assertEqual([r["pid"] for r in rr.filter_replay_processes(self.rows, "pytorch-cuda")], [300])
        self.assertEqual([r["pid"] for r in rr.filter_replay_processes(self.rows, "web server")], [200])
        self.assertEqual(rr.filter_replay_processes(self.rows, "no-such-match"), [])

    def test_all_eight_replay_sorts(self):
        self.assertEqual(rr.REPLAY_SORTS, ("impact", "cpu", "ram", "vram", "io", "handles", "name", "pid"))
        diff_scores = {(200, 1003): 99.0, (300, 1001): 20.0}
        expected = {
            "impact": [200, 300, 100],
            "cpu": [100, 300, 200],
            "ram": [200, 300, 100],
            "vram": [300, 200, 100],
            "io": [100, 200, 300],
            "handles": [100, 200, 300],
            "name": [300, 200, 100],
            "pid": [100, 200, 300],
        }
        for mode, pids in expected.items():
            ordered = rr.sort_replay_processes(self.rows, mode, diff_scores=diff_scores)
            self.assertEqual([r["pid"] for r in ordered], pids, f"Mismatch for sort={mode}")

    def test_map_replay_lines_detail_wrapping_and_filetime_precision(self):
        stamp = 134100001112223332
        row = make_process(
            5150,
            created=stamp,
            name="python.exe",
            description="long replay cmdline " * 30,
            cpu=44.0,
            vram=6 * GiB,
            gpu=60.0,
        )
        rendered = render_lines(rr.ReplayProcessTable([row], detail=True, has_gpu=True), 190)
        assert_fits_width(self, rendered, 190)
        assert_no_live_process_meta(self, rendered)
        mapping = rr.map_replay_lines(rendered, [row])
        self.assertGreater(len(mapping), 3)
        self.assertEqual(set(mapping.values()), {(5150, stamp)})
        self.assertEqual(set(mapping.keys()), set(range(2, len(rendered) + 1)))
        # Ensure integer precision was not degraded to float.
        mapped_created = next(iter(mapping.values()))[1]
        self.assertIsInstance(mapped_created, int)
        self.assertEqual(mapped_created, stamp)
        # Empty allowed rows returns empty mapping.
        self.assertEqual(rr.map_replay_lines(rendered, []), {})

    def test_map_replay_lines_covers_biggest_changes_and_500_rows(self):
        rows = [make_process(1000 + i, created=134100001112220000 + i, cpu=float(i % 90)) for i in range(500)]
        rendered = render_lines(rr.ReplayProcessTable(rows, has_gpu=False), 190)
        assert_fits_width(self, rendered, 190)
        assert_no_live_process_meta(self, rendered)
        self.assertEqual(len(rendered), 501)
        mapping = rr.map_replay_lines(rendered, rows)
        self.assertEqual(len(mapping), 500)
        self.assertEqual(len(set(mapping.values())), 500)

        # Also verify biggest changes rows carry gpuwatch_replay_process (never gpuwatch_process).
        diff = make_diff(with_gpu=True)
        state = rr.ReplayViewState(frame=make_frame(with_gpu=True), diff=diff)
        bc_lines = render_lines(rr.render_biggest_changes(state, 190), 190)
        assert_fits_width(self, bc_lines, 190)
        assert_no_live_process_meta(self, bc_lines)
        bc_map = rr.map_replay_lines(bc_lines, diff["changes"])
        self.assertEqual(len(bc_map), 3)
        self.assertIn((4200, 134100001112223332), bc_map.values())


class PlainSummaryTests(unittest.TestCase):
    def test_render_plain_summary_with_spikes_and_diffs(self):
        tl = make_mixed_timeline()
        spikes = [e for e in tl if e.get("spike_score", 0) >= 1.0]
        diff = make_diff(tl[-15]["ts"], tl[-1]["ts"], with_gpu=True)
        stats = {
            "host": "workstation-a",
            "cpu_brand": "AMD Ryzen 9 9950X",
            "gpu_name": "NVIDIA GeForce RTX 5090",
            "frames": 1800,
            "rollups": 240,
            "db_bytes": int(6.2 * MiB),
            "mode": "clip.sqlite",
        }
        for width in (120, 160, 220):
            summary = rr.render_plain_summary(stats, tl, spikes, [diff], width=width)
            rendered = render_lines(summary, width)
            assert_fits_width(self, rendered, width)
            assert_no_live_process_meta(self, rendered)
            txt = "\n".join("".join(s.text for s in line) for line in rendered)
            self.assertIn("REPLAY SUMMARY", txt)
            self.assertIn("READ-ONLY HISTORY", txt)
            self.assertIn("detected spikes (2)", txt)
            self.assertIn("CPU, DISK, VRAM", txt)
            self.assertIn("python.exe", txt)
            self.assertIn("+1 spawned", txt)

    def test_render_plain_summary_empty_recording(self):
        summary = rr.render_plain_summary({"host": "WORKSTATION-B", "frames": 0, "rollups": 0}, [], [], [], width=140)
        rendered = render_lines(summary, 140)
        assert_fits_width(self, rendered, 140)
        assert_no_live_process_meta(self, rendered)
        txt = "\n".join("".join(s.text for s in line) for line in rendered)
        self.assertIn("REPLAY SUMMARY", txt)
        self.assertIn("No spikes exceeded threshold", txt)
        self.assertIn("No diff windows available", txt)

    def test_render_plain_summary_accepts_spike_indices_and_flat_recorder_schema(self):
        base = 1766700000.0
        tl = [
            {
                "id": 1, "tier": "1s", "ts": base, "tab": "cpu", "cpu": 18.0, "gpu": 5.0,
                "ram_pct": 25.0, "vram_pct": 12.0, "disk_lat": 0.4, "ready_q": 1.0,
                "spike_score": 0.0, "spike_tags": [], "gap_before": None,
            },
            {
                "id": 2, "tier": "1s", "ts": base + 10.0, "tab": "cpu", "cpu": 94.0, "gpu": 89.0,
                "ram_pct": 48.0, "vram_pct": 72.0, "disk_lat": 64.5, "ready_q": 14.0,
                "spike_score": 3.2, "spike_tags": ["CPU", "DISK", "VRAM"], "gap_before": 10.0,
            },
        ]
        # Flat FlightRecorder.get_frame() + diff_frames() synthetic dicts
        frame = {
            "id": 2,
            "tier": "1s",
            "ts": base + 10.0,
            "tab": "cpu",
            "gap_before": 10.0,
            "spike_score": 3.2,
            "spike_tags": ["CPU", "DISK", "VRAM"],
            "meta": {"host": "workstation-a", "cpu_brand": "AMD Ryzen 9 9950X", "gpu_name": "RTX 5090", "logical_cores": 32},
            "sensors": {
                "cpu_util": 94.0, "cpu_busy": 88.0, "cpu_mhz": 5500.0, "ready_q": 14.0, "ctx_s": 145000.0,
                "ram_used": int(16.0 * GiB), "ram_total": int(64.0 * GiB), "ram_standby": int(14.0 * GiB),
                "commit_used": int(21.0 * GiB), "commit_limit": int(72.0 * GiB), "np_pool": int(1.2 * GiB),
                "page_reads_s": 510.0, "disk_read_bps": 320.0 * MiB, "disk_write_bps": 180.0 * MiB,
                "disk_lat_ms": 64.5, "busiest_disk": "D:", "busiest_pct": 97.0,
                "net_rx_bps": 25.0 * MiB, "net_tx_bps": 4.0 * MiB,
                "gpu_util": 89.0, "gpu_mem_used": int(23.0 * GiB), "gpu_mem_total": int(32.0 * GiB),
                "gpu_copy_max": 58.0, "gpu_temp": 73.0, "gpu_power": 420.0,
            },
            "processes": [
                {
                    "proc_id": 11, "pid": 4242, "created": 1766699900.25, "name": "llama-server.exe",
                    "exe": r"C:\AI\llama-server.exe", "cmdline": "llama-server.exe -m model.gguf",
                    "stack": ["ggml-CUDA", "CUDA"], "description": "llama-server model.gguf",
                    "cpu": 65.0, "kernel": 3.0, "mem": int(6.0 * GiB), "ws": int(6.2 * GiB),
                    "commit": int(7.0 * GiB), "threads": 32, "handles": 720, "io": 150.0 * MiB,
                    "read": 140.0 * MiB, "write": 10.0 * MiB, "hard": 2.0,
                    "vram_local": None, "vram_ded": int(18.0 * GiB), "vram_shared": int(128 * MiB),
                    "gpu": 89.0, "spawned": True, "exited": False,
                },
            ],
            "exited": [],
        }
        diff = {
            "before_ts": base,
            "after_ts": base + 10.0,
            "dt": 10.0,
            "sensors": {
                "cpu_util": {"before": 18.0, "after": 94.0, "delta": 76.0},
                "cpu_mhz": {"before": 4600.0, "after": 5500.0, "delta": 900.0},
                "disk_lat_ms": {"before": 0.4, "after": 64.5, "delta": 64.1},
                "busiest_disk": {"before": "C:", "after": "D:", "delta": None},
                "busiest_pct": {"before": 2.0, "after": 97.0, "delta": 95.0},
                "gpu_util": {"before": 5.0, "after": 89.0, "delta": 84.0},
                "gpu_mem_used": {"before": int(4.0 * GiB), "after": int(23.0 * GiB), "delta": int(19.0 * GiB)},
                "gpu_mem_total": {"before": int(32.0 * GiB), "after": int(32.0 * GiB), "delta": 0},
                "gpu_copy_max": {"before": 0.0, "after": 58.0, "delta": 58.0},
            },
            "changes": [
                {
                    "proc_id": 11, "pid": 4242, "created": 1766699900.25, "name": "llama-server.exe",
                    "description": "llama-server model.gguf", "status": "spawned",
                    "d_cpu": 65.0, "d_mem": int(6.0 * GiB), "d_vram": int(18.0 * GiB),
                    "d_io": 150.0 * MiB, "d_handles": 720, "cpu": 65.0,
                    "mem": int(6.0 * GiB), "vram": int(18.0 * GiB), "io": 150.0 * MiB, "score": 310.0,
                },
                {
                    "proc_id": 12, "pid": 9001, "created": 1766699800.0, "name": "old.exe",
                    "description": "finished job", "status": "exited",
                    "d_cpu": -20.0, "d_mem": -int(512 * MiB), "d_vram": None,
                    "d_io": -10.0 * MiB, "d_handles": -100, "cpu": 0.0,
                    "mem": 0, "vram": None, "io": 0.0, "score": 95.0,
                },
            ],
            "spawned_count": 1,
            "exited_count": 1,
        }
        stats = {
            "frames": 2, "rollups": 0, "db_bytes": 512 * 1024, "mode": "memory",
            "host": "workstation-a", "cpu_brand": "AMD Ryzen 9 9950X", "gpu_name": "RTX 5090",
        }
        # 1) Full replay wall with flat FlightRecorder dicts
        state = rr.ReplayViewState(frame=frame, diff=diff, timeline=tl, cursor=1, stats=stats, live_ts=base + 10.0)
        wall_lines = render_lines(rr.render_replay(state, 190, desktop=True), 190)
        assert_fits_width(self, wall_lines, 190)
        assert_no_live_process_meta(self, wall_lines)
        wall_txt = "\n".join("".join(s.text for s in line) for line in wall_lines)
        self.assertIn(":memory:", wall_txt)
        self.assertIn("18% -> 94% (+76%)", wall_txt)
        self.assertIn("0.4 -> 64.5 ms", wall_txt)
        self.assertIn("D: 2% -> 97% (+95%)", wall_txt)
        self.assertIn("4.0 -> 23.0G (+19.0G)", wall_txt)
        self.assertIn("exited (was 512M)", wall_txt)
        self.assertIn("18.0G", wall_txt)
        self.assertNotIn("{'before'", wall_txt)

        # 2) Plain summary passing integer spike indices (as returned by FlightRecorder.find_spikes)
        summary = rr.render_plain_summary(stats, tl, [1], [diff], width=160)
        sum_lines = render_lines(summary, 160)
        assert_fits_width(self, sum_lines, 160)
        assert_no_live_process_meta(self, sum_lines)
        sum_txt = "\n".join("".join(s.text for s in line) for line in sum_lines)
        self.assertIn("detected spikes (1)", sum_txt)
        self.assertIn("64.5", sum_txt)
        self.assertIn("llama-server.exe", sum_txt)
        self.assertIn("CLIP", sum_txt)
        self.assertNotIn("LIVE", sum_txt)

    def test_qa_polish_tab_pill_tab_mismatch_and_console_vs_desktop_footer(self):
        base = 1766700000.0
        gpu_frame = make_frame(base + 10.0, tier="10s", with_gpu=True, tab="gpu")
        cpu_frame = make_frame(base + 10.0, tier="10s", with_gpu=False, tab="cpu")
        mismatch_diff = {
            "before_ts": base,
            "after_ts": base + 10.0,
            "dt": 10.0,
            "tab_mismatch": True,
            "sensors": {},
            "changes": [],
            "spawned_count": 0,
            "exited_count": 0,
        }

        gpu_hdr = render_text(rr.render_replay_header(rr.ReplayViewState(frame=gpu_frame), 190), 190)
        cpu_hdr = render_text(rr.render_replay_header(rr.ReplayViewState(frame=cpu_frame), 190), 190)
        self.assertIn("[GPU]", gpu_hdr)
        self.assertNotIn("[CPU]", gpu_hdr)
        self.assertIn("[CPU]", cpu_hdr)
        self.assertNotIn("[GPU]", cpu_hdr)

        st = rr.ReplayViewState(frame=cpu_frame, diff=mismatch_diff, timeline=[{"ts": base + 10.0, "tab": "cpu", "cpu": 50.0}], cursor=0)
        sensor_txt = render_text(rr.render_sensor_diff(st, 190), 190)
        changes_txt = render_text(rr.render_biggest_changes(st, 190), 190)
        note = "Anchor and playhead are on different tabs (press m to re-anchor)"
        self.assertIn(note, sensor_txt)
        self.assertIn(note, changes_txt)
        self.assertIn("96%", sensor_txt)
        self.assertNotIn("->", sensor_txt)

        desktop_txt = render_text(rr.render_replay(st, 190, desktop=True), 190)
        console_txt = render_text(rr.render_replay(st, 190, desktop=False), 190)
        self.assertIn("Shift+Left/Right 10s", desktop_txt)
        self.assertIn("Ctrl+Left/Right 10s", console_txt)
        self.assertNotIn("Shift+Left/Right 10s", console_txt)

        # Also confirm live CPUWatch footer advertises Instant Replay on non-NVIDIA hosts.
        import cpuwatch
        import cpuwatch_render
        from test_cpuwatch import row as cpu_row, snapshot as cpu_snapshot
        cpu_wall = render_text(cpuwatch_render.render(cpuwatch.CpuState(cpu_snapshot([cpu_row(100)])), 190), 190)
        self.assertIn("h replay", cpu_wall)


if __name__ == "__main__":
    unittest.main()
