"""End-to-end integration tests for Instant Replay across runtime, GUI, and CLI."""

import io
import os
from pathlib import Path
import queue
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, Mock, patch

from rich.console import Console

import gpuwatch
import gpuwatch_gui as gui
import gpuwatch_history as hist
import gpuwatch_replay_render as rr
import gpuwatch_runtime as runtime


MIB = 1024 * 1024
GIB = 1024 * MIB


def _cpu_row(pid, name, *, created=1000.0, cpu=5.0, mem=128 * MIB, io_bps=0.0,
             handles=200, threads=8, cmdline=None, stack=("Python",)):
    return {
        "pid": pid,
        "created": created,
        "name": name,
        "cpu": cpu,
        "kernel": round(cpu * 0.2, 2) if cpu is not None else None,
        "mem": mem,
        "ws": mem + 16 * MIB,
        "commit": mem + 32 * MIB,
        "threads": threads,
        "handles": handles,
        "io": io_bps,
        "read": io_bps,
        "write": 0.0,
        "hard": 0.0,
        "e": {
            "pid": pid,
            "name": name,
            "created": created,
            "exe": rf"C:\Apps\{name}",
            "cmdline": cmdline if cmdline is not None else [name, "--worker"],
            "stack": tuple(stack),
            "description": f"{name} task",
        },
    }


def _cpu_packet(ts, rows, *, utility=15.0, busy=12.0, latency_ms=0.5,
                ram_used=16 * GIB, ram_total=64 * GIB, gpu_util=5.0,
                gpu_mem_used=2 * GIB, gpu_mem_total=24 * GIB):
    return {
        "tab": "cpu",
        "tick_n": 1,
        "timestamp": ts,
        "sample_ms": 4.2,
        "interval": 1.0,
        "source": "fixture",
        "diagnostic": "",
        "gpu": {
            "util": gpu_util,
            "used": gpu_mem_used,
            "total": gpu_mem_total,
            "temp": 45.0,
            "power": 50.0,
        },
        "system": {
            "host": "TEST-HOST",
            "brand": "Test CPU",
            "logical": 16,
            "utility": utility,
            "busy": busy,
            "user": busy * 0.8,
            "kernel": busy * 0.2,
            "dpc": 0.1,
            "isr": 0.05,
            "actual_mhz": 4800.0,
            "queue": 1.0,
            "context_s": 20000.0,
            "calls_s": 80000.0,
            "irq_s": 3000.0,
            "dpc_s": 1000.0,
            "processes": len(rows),
            "threads": 1200,
            "handles": 40000,
            "used": ram_used,
            "total": ram_total,
            "standby": 8 * GIB,
            "modified": 256 * MIB,
            "free": max(0, ram_total - ram_used - 8 * GIB),
            "commit": ram_used + 2 * GIB,
            "commit_limit": ram_total + 16 * GIB,
            "nonpaged": 512 * MIB,
            "paged": 512 * MIB,
            "page_reads_s": 2.0,
            "read_bps": 1 * MIB,
            "write_bps": 1 * MIB,
            "latency_ms": latency_ms,
            "disk_queue": 0.0,
            "busiest_disk": "C:",
            "active_pct": 2.0,
            "rx_bps": 1024.0,
            "tx_bps": 1024.0,
            "lps": ({"group": 0, "index": 0, "label": "L3-0", "parked": False, "busy": busy},),
        },
        "rows": rows,
    }


def _gpu_packet(ts, pid=700, name="train.exe", *, vram=4 * GIB, gpu_util=60.0):
    return {
        "tab": "gpu",
        "tick_n": 1,
        "timestamp": ts,
        "sample_ms": 6.0,
        "interval": 1.0,
        "static": {"name": "NVIDIA RTX Test"},
        "sample": {
            "util_gpu": gpu_util,
            "mem_used": vram,
            "mem_total": 24 * GIB,
            "temp": 64.0,
            "power_instant": 220000.0,
        },
        "system": {"cpu_percent": 20.0, "ram_used": 18 * GIB, "ram_total": 64 * GIB},
        "ded_sum": vram,
        "sh_sum": 128 * MIB,
        "rows": [
            {
                "pid": pid,
                "local": vram,
                "ded": vram,
                "sh": 128 * MIB,
                "gpu": gpu_util,
                "eng": {"3D": 10.0, "Compute": gpu_util, "Copy": 5.0},
                "pu": {"sm": int(gpu_util)},
                "bogus": False,
                "ded_bad": False,
                "e": {
                    "pid": pid,
                    "name": name,
                    "created": 2000.0,
                    "exe": rf"C:\AI\{name}",
                    "cmdline": [name, "--epochs", "10"],
                    "stack": ["PyTorch-CUDA", "CUDA"],
                    "cpu": 18.0,
                    "rss": 2 * GIB,
                    "threads": 16,
                },
            }
        ],
    }


def _populate_recorder(recorder, base_ts=1766700000.0, *, count=15, spike_indices=(5, 11)):
    """Record synthetic frames with known processes, spawns, exits, and spikes."""
    for i in range(count):
        ts = base_ts + i
        is_spike = i in spike_indices
        rows = [
            _cpu_row(
                100, "idle.exe", created=900.0, cpu=2.0, mem=256 * MIB,
                cmdline=["idle.exe", "--stay"], stack=("Python",),
            ),
            _cpu_row(
                200, "builder.exe", created=950.0,
                cpu=92.0 if is_spike else 12.0,
                mem=(4 * GIB) if is_spike else (512 * MIB),
                io_bps=(180 * MIB) if is_spike else (2 * MIB),
                handles=1800 if is_spike else 300,
                cmdline=["builder.exe", "--target", "release"],
                stack=(".NET", "CUDA"),
            ),
        ]
        if i >= 4 and i < 10:
            rows.append(_cpu_row(
                300, "burst.exe", created=base_ts + 4.0,
                cpu=40.0 if is_spike else 8.0,
                mem=1 * GIB,
                cmdline=["burst.exe", "--spike-job"],
                stack=("Node/V8",),
            ))
        pkt = _cpu_packet(
            ts,
            rows,
            utility=96.0 if is_spike else 15.0,
            busy=91.0 if is_spike else 12.0,
            latency_ms=65.0 if is_spike else 0.5,
            ram_used=(30 * GIB) if is_spike else (16 * GIB),
        )
        recorder.record(pkt)


class FakeWorker:
    def __init__(self, *args):
        self.snapshots = queue.Queue(maxsize=1)
        self.start = Mock()
        self.close = Mock()
        self.join = Mock()
        self.set_interval = Mock()

    def is_alive(self):
        return not self.close.called


class CoordinatorRecorderTests(unittest.TestCase):
    def setUp(self):
        for name in ("DashboardWorker", "_CpuWorker", "_SummaryWorker"):
            self.enterContext(patch.object(runtime, name, FakeWorker))

    def test_coordinator_records_cpu_and_gpu_snapshots_and_reports_stats(self):
        co = runtime.DashboardCoordinator(Mock(), tab="gpu")
        self.addCleanup(co.close)
        co._workers["gpu"].snapshots.put_nowait(_gpu_packet(1766700000.0))
        pkt_gpu = co.poll()
        self.assertEqual(pkt_gpu["tab"], "gpu")

        co.select_tab("cpu")
        co._workers["cpu"].snapshots.put_nowait(_cpu_packet(1766700001.0, [_cpu_row(101, "alpha.exe")]))
        pkt_cpu = co.poll()
        self.assertEqual(pkt_cpu["tab"], "cpu")

        stats = co.history_stats()
        self.assertEqual(stats["frames"], 2)
        self.assertEqual(stats["mode"], "memory")
        tl = co.recorder.timeline(zoom="all")
        self.assertEqual([e["tab"] for e in tl], ["gpu", "cpu"])
        f_gpu = co.recorder.get_frame(tl[0]["id"], tier="1s", tab="gpu")
        f_cpu = co.recorder.get_frame(tl[1]["id"], tier="1s", tab="cpu")
        self.assertEqual(f_gpu["processes"][0]["name"], "train.exe")
        self.assertEqual(f_cpu["processes"][0]["name"], "alpha.exe")

    def test_coordinator_poll_is_fail_soft_on_minimal_or_broken_recorder(self):
        broken = Mock()
        broken.record.side_effect = RuntimeError("recorder boom")
        broken.stats.side_effect = RuntimeError("stats boom")
        co = runtime.DashboardCoordinator(Mock(), tab="cpu", recorder=broken)
        self.addCleanup(co.close)
        co._workers["cpu"].snapshots.put_nowait({"rows": []})
        pkt = co.poll()
        self.assertEqual(pkt["tab"], "cpu")
        broken.record.assert_called_once()
        self.assertEqual(co.history_stats(), {})

    def test_record_wal_persists_across_close_and_reopens_readonly(self):
        with tempfile.TemporaryDirectory() as tmp:
            wal_path = Path(tmp) / "session.sqlite"
            co = runtime.DashboardCoordinator(Mock(), tab="cpu", record_path=wal_path)
            co._workers["cpu"].snapshots.put_nowait(_cpu_packet(1766700000.0, [_cpu_row(50, "one.exe")]))
            co.poll()
            co._workers["cpu"].snapshots.put_nowait(_cpu_packet(1766700001.0, [_cpu_row(50, "one.exe", cpu=88.0)], utility=95.0))
            co.poll()
            self.assertEqual(co.history_stats()["mode"], "wal")
            co.close()
            self.assertTrue(wal_path.exists())

            ro = runtime.DashboardCoordinator(Mock(), replay_path=wal_path)
            try:
                self.assertTrue(ro.replay_only)
                self.assertEqual(ro._workers, {})
                self.assertEqual(ro.history_stats()["mode"], "clip")
                self.assertEqual(ro.history_stats()["frames"], 2)
            finally:
                ro.close()

    def test_replay_only_coordinator_starts_no_workers_and_ignores_select_tab(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "clip.sqlite"
            with hist.FlightRecorder(clip) as rec:
                _populate_recorder(rec, count=4, spike_indices=())
            co = runtime.DashboardCoordinator(Mock(), replay_path=clip)
            try:
                self.assertTrue(co.replay_only)
                self.assertEqual(co._workers, {})
                self.assertIsNone(co.poll())
                co.select_tab("cpu")
                co.select_tab("gpu")
                co.set_paused(True)
                co.set_paused(False)
                self.assertEqual(co._workers, {})
            finally:
                co.close()

    def test_coordinator_closes_owned_recorder_but_not_injected_recorder(self):
        injected = hist.FlightRecorder()
        self.addCleanup(injected.close)
        co = runtime.DashboardCoordinator(Mock(), tab="cpu", recorder=injected)
        co.close()
        # Injected recorder must remain usable after coordinator closes.
        self.assertEqual(injected.stats()["frames"], 0)

        owned_co = runtime.DashboardCoordinator(Mock(), tab="cpu")
        rec = owned_co.recorder
        owned_co.close()
        self.assertTrue(rec._closed)

    def test_close_wait_false_keeps_recorder_open_until_wait_true(self):
        co = runtime.DashboardCoordinator(Mock(), tab="cpu")
        self.addCleanup(co.close)
        co._workers["cpu"].snapshots.put_nowait(_cpu_packet(1766700000.0, [_cpu_row(51, "keep.exe")]))
        co.poll()
        co.close(wait=False)
        self.assertEqual(co._workers, {})
        self.assertFalse(co.recorder._closed)
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp) / "inflight.sqlite"
            info = co.recorder.export_clip(dest)
            self.assertEqual(info["frames"], 1)
            self.assertTrue(dest.exists())
        co.close(wait=True)
        self.assertTrue(co.recorder._closed)


class GuiReplayModeTests(unittest.TestCase):
    def _make_headless_wall(self, recorder, *, replay_only=False):
        wall = gui.DataWall.__new__(gui.DataWall)
        wall.root = MagicMock()
        wall.text = MagicMock()
        wall.status = MagicMock()
        wall.indicator = MagicMock()
        wall.backend = gpuwatch
        wall.views = {"gpu": runtime.View("vram"), "cpu": runtime.View("cpu")}
        wall.active = "cpu"
        wall.sort = "cpu"
        wall.show_all = True
        wall.detail = False
        wall.all_sensors = False
        wall.paused = False
        wall.interval = 1.0
        wall.closing = False
        wall.frames = 0
        wall.menu_request = 0
        wall.last_error = {}
        wall.restore_scroll = None
        wall.styles = {}
        wall.frame_lines = None
        wall.selected_key = None
        wall.rows_by_key = {}
        wall.line_map = {}
        wall.args = SimpleNamespace(width=190, ticks=0)
        wall.normal_font = Mock()
        wall.normal_font.measure.return_value = 7
        wall.bold_font = Mock()
        wall.tab_buttons = {"gpu": Mock(), "cpu": Mock()}
        wall.replay_tab_button = Mock()
        wall.replay_bar = Mock()
        wall.menu = Mock()
        wall.replay_menu = Mock()
        wall.search = Mock()
        wall.search_var = Mock()
        wall.search_job = None
        self._query = ""
        wall.search_var.get.side_effect = lambda: self._query
        wall.search_var.set.side_effect = lambda val: setattr(self, "_query", val)
        wall.text.xview.return_value = (0.0, 1.0)
        wall.text.yview.return_value = (0.0, 1.0)
        wall.text.winfo_width.return_value = 1400
        wall.text.index.return_value = "1.0"
        wall.snapshot = _cpu_packet(1766700014.0, [_cpu_row(100, "idle.exe")])
        wall.write_message = Mock()
        wall.apply_frame = Mock()
        wall.highlight_selection = Mock()
        wall.replay_mode = False
        wall.replay_only = replay_only
        wall.replay_zoom = "all"
        wall.replay_sort = "impact"
        wall.replay_detail = False
        wall.replay_cursor = -1
        wall.replay_anchor = None
        wall.replay_timeline = []
        wall.replay_frame = None
        wall.replay_before_frame = None
        wall.replay_diff = None
        wall.replay_selected_key = None
        wall.replay_line_map = {}
        wall.replay_rows_by_key = {}
        wall.replay_status_note = ""
        wall.replay_query = ""
        wall.worker = Mock()
        wall.worker.active = "cpu"
        wall.worker.errors = {}
        wall.worker.recorder = recorder
        wall.worker.replay_only = replay_only
        wall.worker.history_stats.side_effect = recorder.stats
        wall.worker.latest.return_value = wall.snapshot
        wall.worker.poll.return_value = None
        return wall

    def test_headless_gui_init_live_and_replay_clip_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "clip.sqlite"
            with hist.FlightRecorder(clip) as rec:
                _populate_recorder(rec, count=6, spike_indices=(3,))

            root = MagicMock()
            root.winfo_screenwidth.return_value = 1600
            root.winfo_screenheight.return_value = 900
            args = SimpleNamespace(
                tab="cpu", gpu=0, interval=1.0, detail=False, width=190, ticks=0,
                replay=str(clip), record=None, history_minutes=30.0, rollup_hours=6.0,
            )
            with patch.object(gui, "tk") as mtk, patch.object(gui, "ttk"), patch.object(gui, "font"), \
                    patch.object(gui, "ActionQueue"), patch.object(gui, "OverflowScrollbar"), \
                    patch.object(gui, "hold_redraw"):
                mtk.StringVar.return_value.get.return_value = ""
                wall = gui.DataWall(root, gpuwatch, args)
                try:
                    self.assertTrue(wall.replay_only)
                    self.assertTrue(wall.replay_mode)
                    self.assertEqual(set(wall.tab_buttons), {"cpu", "gpu"})
                    self.assertIsNotNone(wall.replay_tab_button)
                    self.assertEqual(wall.line_map, {})
                    self.assertGreater(len(wall.replay_line_map), 0)
                    self.assertEqual(wall.replay_cursor, 5)
                    self.assertEqual(wall.worker._workers, {})
                    wall.replay_bar.grid.assert_called()
                    wall.close()
                finally:
                    wall.worker.close()

    def test_toggle_replay_preserves_live_view_and_replay_only_blocks_exit(self):
        rec = hist.FlightRecorder()
        self.addCleanup(rec.close)
        _populate_recorder(rec, count=10, spike_indices=(5,))
        wall = self._make_headless_wall(rec, replay_only=False)
        self._query = "live-filter"
        wall.sort = "ram"
        wall.detail = True

        wall.handle_key("h")
        self.assertTrue(wall.replay_mode)
        self.assertEqual(wall.line_map, {})
        self.assertEqual(wall.replay_cursor, 9)
        self.assertEqual(self._query, "")
        wall.replay_bar.grid.assert_called_once()

        self._query = "builder"
        wall.handle_key("h")
        self.assertFalse(wall.replay_mode)
        self.assertEqual(wall.sort, "ram")
        self.assertTrue(wall.detail)
        self.assertEqual(self._query, "live-filter")
        wall.replay_bar.grid_remove.assert_called_once()

        # In replay_only clip mode, h / 1 / 2 / Tab stay in replay and show read-only note.
        clip_wall = self._make_headless_wall(rec, replay_only=True)
        clip_wall.enter_replay()
        for key in ("h", "1", "2", "\t"):
            clip_wall.handle_key(key)
            self.assertTrue(clip_wall.replay_mode)
            self.assertIn("saved clip", clip_wall.replay_status_note.lower())

    def test_stepping_home_end_and_shift_jumps(self):
        rec = hist.FlightRecorder()
        self.addCleanup(rec.close)
        _populate_recorder(rec, count=15, spike_indices=(5, 11))
        wall = self._make_headless_wall(rec)
        wall.enter_replay()
        self.assertEqual(wall.replay_cursor, 14)

        wall.handle_key("Left")
        self.assertEqual(wall.replay_cursor, 13)
        wall.handle_key("Right")
        self.assertEqual(wall.replay_cursor, 14)
        wall.handle_key("Shift-Left")
        self.assertEqual(wall.replay_cursor, 4)
        wall.handle_key("Shift-Right")
        self.assertEqual(wall.replay_cursor, 14)
        wall.handle_key("Home")
        self.assertEqual(wall.replay_cursor, 0)
        wall.handle_key("Left")  # clamped at 0
        self.assertEqual(wall.replay_cursor, 0)
        wall.handle_key("End")
        self.assertEqual(wall.replay_cursor, 14)
        wall.handle_key("Right")  # clamped at 14
        self.assertEqual(wall.replay_cursor, 14)

        # Also verify key_event with keysym + Shift bit dispatches properly.
        wall.key_event(SimpleNamespace(widget=wall.text, char="", keysym="Left", state=1))
        self.assertEqual(wall.replay_cursor, 4)
        wall.key_event(SimpleNamespace(widget=wall.text, char="", keysym="Right", state=0))
        self.assertEqual(wall.replay_cursor, 5)

    def test_spike_jumping_wraps_and_reports_empty_spikes_note(self):
        rec = hist.FlightRecorder()
        self.addCleanup(rec.close)
        _populate_recorder(rec, count=15, spike_indices=(5, 11))
        wall = self._make_headless_wall(rec)
        wall.enter_replay()

        wall.handle_key("[")
        self.assertEqual(wall.replay_cursor, 11)
        self.assertIn("2/2", wall.replay_status_note)
        wall.handle_key("[")
        self.assertEqual(wall.replay_cursor, 5)
        self.assertIn("1/2", wall.replay_status_note)
        wall.handle_key("]")
        self.assertEqual(wall.replay_cursor, 11)
        wall.handle_key("]")
        self.assertEqual(wall.replay_cursor, 5)  # wrapped cleanly

        # Empty spikes recording displays explicit note.
        calm = hist.FlightRecorder()
        self.addCleanup(calm.close)
        _populate_recorder(calm, count=6, spike_indices=())
        calm_wall = self._make_headless_wall(calm)
        calm_wall.enter_replay()
        calm_wall.handle_key("[")
        self.assertEqual(calm_wall.replay_status_note, "No spikes recorded yet")
        self.assertEqual(calm_wall.replay_cursor, 5)

    def test_anchor_pin_toggle_and_unconditional_clear(self):
        rec = hist.FlightRecorder()
        self.addCleanup(rec.close)
        _populate_recorder(rec, count=12, spike_indices=(8,))
        wall = self._make_headless_wall(rec)
        wall.enter_replay()
        wall.seek_replay(2)
        wall.handle_key("m")
        self.assertEqual(wall.replay_anchor, 2)

        wall.seek_replay(8)
        self.assertIsNotNone(wall.replay_diff)
        self.assertEqual(wall.replay_diff["before_ts"], wall.replay_timeline[2]["ts"])
        self.assertEqual(wall.replay_diff["after_ts"], wall.replay_timeline[8]["ts"])

        # Pressing M clears anchor unconditionally even when cursor != anchor.
        wall.handle_key("M")
        self.assertIsNone(wall.replay_anchor)

        # Pressing m twice on the same frame pins then clears.
        wall.handle_key("m")
        self.assertEqual(wall.replay_anchor, 8)
        wall.handle_key("m")
        self.assertIsNone(wall.replay_anchor)

    def test_zoom_toggle_preserves_nearest_timestamp_across_rollups_and_high_res(self):
        rec = hist.FlightRecorder(high_res_seconds=20, rollup_seconds=3600, rollup_bucket_seconds=10)
        self.addCleanup(rec.close)
        base = 1766700000.0
        for i in range(40):
            rec.record(_cpu_packet(base + i, [_cpu_row(100, "idle.exe", cpu=5.0)]))
        rec.maintenance(now_ts=base + 39)

        all_tl = rec.timeline(zoom="all")
        hr_tl = rec.timeline(zoom="high_res")
        self.assertTrue(any(e["tier"] == "10s" for e in all_tl))
        self.assertTrue(all(e["tier"] == "1s" for e in hr_tl))

        wall = self._make_headless_wall(rec)
        wall.enter_replay()
        self.assertEqual(wall.replay_zoom, "all")
        # Move to a 1s frame inside all_tl, then toggle to high_res and back.
        target_ts = hr_tl[5]["ts"]
        target_idx = next(i for i, e in enumerate(all_tl) if e["ts"] == target_ts)
        wall.seek_replay(target_idx)
        wall.handle_key("z")
        self.assertEqual(wall.replay_zoom, "high_res")
        self.assertEqual(wall.replay_timeline[wall.replay_cursor]["ts"], target_ts)

        wall.handle_key("z")
        self.assertEqual(wall.replay_zoom, "all")
        self.assertEqual(wall.replay_timeline[wall.replay_cursor]["ts"], target_ts)

        # Move to a 10s rollup, then zoom to high_res -> clamps cleanly to nearest high-res frame.
        wall.seek_replay(0)
        self.assertEqual(wall.replay_timeline[0]["tier"], "10s")
        wall.handle_key("z")
        self.assertEqual(wall.replay_zoom, "high_res")
        self.assertEqual(wall.replay_cursor, 0)

    def test_sort_cycling_detail_toggle_and_live_filter_in_replay(self):
        rec = hist.FlightRecorder()
        self.addCleanup(rec.close)
        _populate_recorder(rec, count=6, spike_indices=(5,))
        wall = self._make_headless_wall(rec)
        wall.enter_replay()

        seen_sorts = [wall.replay_sort]
        for _ in range(len(rr.REPLAY_SORTS) - 1):
            wall.handle_key("s")
            seen_sorts.append(wall.replay_sort)
        self.assertEqual(tuple(seen_sorts), rr.REPLAY_SORTS)

        self.assertFalse(wall.replay_detail)
        wall.handle_key("c")
        self.assertTrue(wall.replay_detail)

        # Live filter narrows rendered replay lines to matching process only.
        self._query = "builder"
        wall.redraw()
        matched_pids = {key[0] for key in wall.replay_line_map.values()}
        self.assertEqual(matched_pids, {200})

    def test_background_live_polling_records_without_clobbering_playhead(self):
        rec = hist.FlightRecorder()
        self.addCleanup(rec.close)
        _populate_recorder(rec, count=10, spike_indices=(5,))
        wall = self._make_headless_wall(rec)
        wall.actions = Mock()
        wall.enter_replay()
        wall.seek_replay(5)
        pinned_entry = wall.replay_timeline[5]

        # Simulate a new live frame arriving while scrubbed back at index 5.
        new_pkt = _cpu_packet(1766700015.0, [_cpu_row(100, "idle.exe")])
        rec.record(new_pkt)
        wall.worker.poll.return_value = new_pkt
        wall.poll_frame()

        self.assertEqual(len(wall.replay_timeline), 11)
        self.assertEqual(wall.replay_cursor, 5)
        self.assertEqual(wall.replay_timeline[wall.replay_cursor]["id"], pinned_entry["id"])
        self.assertIn("REC", wall.indicator.configure.call_args.kwargs["text"])

    def test_export_clip_runs_off_tk_thread_via_action_queue(self):
        rec = hist.FlightRecorder()
        self.addCleanup(rec.close)
        _populate_recorder(rec, count=8, spike_indices=(5,))
        wall = self._make_headless_wall(rec)
        wall.actions = gui.ActionQueue()
        self.addCleanup(lambda: (wall.actions.close(), wall.actions.thread.join(timeout=2)))
        wall.enter_replay()

        worker_threads = []
        orig_export = rec.export_clip

        def traced_export(dest, **kwargs):
            worker_threads.append(threading.get_ident())
            return orig_export(dest, **kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            dest = str(Path(tmp) / "exported.sqlite")
            with patch.object(rec, "export_clip", side_effect=traced_export), \
                    patch.object(gui.filedialog, "asksaveasfilename", return_value=dest):
                wall.handle_key("e")
                callback, value, error = wall.actions.results.get(timeout=3.0)
                self.assertIsNone(error)
                callback(value, error)
            self.assertEqual(len(worker_threads), 1)
            self.assertNotEqual(worker_threads[0], threading.get_ident())
            self.assertIn("Exported clip", wall.replay_status_note)
            self.assertIn("8 frames", wall.replay_status_note)
            self.assertTrue(Path(dest).exists())
            with hist.FlightRecorder.open_readonly(dest) as reopened:
                self.assertEqual(reopened.stats()["frames"], 8)

    def test_search_focus_suppresses_all_replay_hotkeys_and_nav_keys(self):
        rec = hist.FlightRecorder()
        self.addCleanup(rec.close)
        _populate_recorder(rec, count=6, spike_indices=(3,))
        wall = self._make_headless_wall(rec)
        wall.enter_replay()
        with patch.object(wall, "handle_key") as handle:
            for ch in ("h", "[", "]", "m", "M", "z", "s", "c", "e", "q"):
                wall.key_event(SimpleNamespace(widget=wall.search, char=ch, keysym=ch, state=0))
            for ks in ("Left", "Right", "Home", "End"):
                wall.key_event(SimpleNamespace(widget=wall.search, char="", keysym=ks, state=0))
            handle.assert_not_called()

    def test_read_only_safety_blocks_all_mutations_and_uses_replay_menu_and_archived_details(self):
        rec = hist.FlightRecorder()
        self.addCleanup(rec.close)
        _populate_recorder(rec, count=8, spike_indices=(5,))
        wall = self._make_headless_wall(rec)
        wall.enter_replay()
        wall.seek_replay(5)

        self.assertEqual(wall.line_map, {})
        self.assertGreater(len(wall.replay_line_map), 0)
        sample_line, sample_key = next(iter(wall.replay_line_map.items()))
        wall.text.index.return_value = f"{sample_line}.0"
        wall.select_at(SimpleNamespace(x=10, y=10))
        self.assertEqual(wall.replay_selected_key, sample_key)
        self.assertIsNone(wall.selected_row())
        self.assertIsNotNone(wall.selected_replay_row())

        # Every live process mutation must be strictly blocked in replay mode.
        with patch.object(gui.messagebox, "askyesno") as ask, \
                patch.object(gui, "end_process") as end_p, \
                patch.object(gui, "capture_application") as cap_app, \
                patch.object(gui.actions, "set_process_priority") as set_prio, \
                patch.object(gui.actions, "set_process_eco_qos") as set_eco, \
                patch.object(gui.actions, "open_file_location") as open_loc, \
                patch.object(gui.actions, "action_availability") as avail, \
                patch.object(gui.actions, "get_process_command_line") as live_cmd, \
                patch.object(gui.actions, "inspect_process_details") as live_inspect:
            wall.end_selected()
            wall.end_selected_application()
            wall.set_priority("Normal")
            wall.toggle_eco()
            wall.open_location()
            ask.assert_not_called()
            end_p.assert_not_called()
            cap_app.assert_not_called()
            set_prio.assert_not_called()
            set_eco.assert_not_called()
            open_loc.assert_not_called()

            # Right-click opens read-only replay_menu and never touches live menu or live OS APIs.
            wall.context_menu(SimpleNamespace(x=10, y=10, x_root=100, y_root=100))
            wall.replay_menu.tk_popup.assert_called_once_with(100, 100)
            wall.menu.tk_popup.assert_not_called()
            avail.assert_not_called()

            # Copy command uses archived cmdline directly.
            wall.copy_command()
            live_cmd.assert_not_called()
            wall.root.clipboard_append.assert_called_once()

            # Double-click details uses archived snapshot popup without live OS inspection.
            with patch.object(gui, "tk") as mtk:
                wall.show_details(SimpleNamespace(x=10, y=10))
                mtk.Toplevel.assert_called_once_with(wall.root)
            live_inspect.assert_not_called()

        # Verify archived details formatter contains core snapshot fields.
        sections = gui.format_archived_process_details(wall.selected_replay_row(), wall.replay_frame)
        self.assertIn("Archived Process Snapshot (Read-Only)", sections)
        self.assertIn("Identity", sections)
        self.assertIn("CPU & Memory", sections)
        self.assertIn("I/O & Faults", sections)
        self.assertIn("GPU & VRAM", sections)
        self.assertEqual(sections["Identity"]["PID"], str(sample_key[0]))

    def test_escape_exits_replay_without_closing_app_except_in_clip_or_live(self):
        rec = hist.FlightRecorder()
        self.addCleanup(rec.close)
        _populate_recorder(rec, count=6, spike_indices=(3,))

        # Live replay: Esc exits Replay back to live and does NOT close app.
        wall = self._make_headless_wall(rec, replay_only=False)
        wall.close = Mock()
        wall.enter_replay()
        self.assertTrue(wall.replay_mode)
        wall.handle_key("\x1b")
        self.assertFalse(wall.replay_mode)
        wall.close.assert_not_called()

        # Live mode: Esc closes app.
        wall.handle_key("\x1b")
        wall.close.assert_called_once()

        # Clip mode (--replay): Esc closes app.
        clip_wall = self._make_headless_wall(rec, replay_only=True)
        clip_wall.close = Mock()
        clip_wall.enter_replay()
        clip_wall.handle_key("\x1b")
        clip_wall.close.assert_called_once()

    def test_enter_replay_resets_scroll_to_top_and_exit_restores_live_scroll(self):
        rec = hist.FlightRecorder()
        self.addCleanup(rec.close)
        _populate_recorder(rec, count=6, spike_indices=(3,))
        wall = self._make_headless_wall(rec, replay_only=False)
        wall.text.yview.return_value = (0.65, 1.0)
        wall.text.xview.return_value = (0.20, 1.0)

        wall.enter_replay()
        wall.text.yview_moveto.assert_called_with(0.0)
        wall.text.xview_moveto.assert_called_with(0.0)
        self.assertEqual(wall.views["cpu"].scroll, (0.65, 0.20))

        wall.redraw = Mock()
        wall.exit_replay()
        self.assertEqual(wall.restore_scroll, (0.65, 0.20))

    def test_update_indicator_throttles_sqlite_stats_and_skips_unchanged_configure(self):
        rec = hist.FlightRecorder()
        self.addCleanup(rec.close)
        _populate_recorder(rec, count=5, spike_indices=())
        wall = self._make_headless_wall(rec, replay_only=False)
        wall._indicator_last_ts = 0.0
        wall._indicator_last_text = None
        wall._indicator_last_state = None
        clock = [10.0]
        with patch.object(gui.time, "monotonic", side_effect=lambda: clock[0]), \
                patch.object(gui.time, "time", return_value=wall.snapshot["timestamp"]):
            wall._update_indicator()
            self.assertEqual(wall.worker.history_stats.call_count, 1)
            self.assertEqual(wall.indicator.configure.call_count, 1)

            # Repeated 70 ms polls under 1.0s with unchanged state must not query SQLite or Tk.
            for t in (10.07, 10.14, 10.50, 10.99):
                clock[0] = t
                wall._update_indicator()
            self.assertEqual(wall.worker.history_stats.call_count, 1)
            self.assertEqual(wall.indicator.configure.call_count, 1)

            # After >= 1.0s, stats are refreshed, but unchanged text skips indicator.configure().
            clock[0] = 11.05
            wall._update_indicator()
            self.assertEqual(wall.worker.history_stats.call_count, 2)
            self.assertEqual(wall.indicator.configure.call_count, 1)

            # State change (pause) refreshes immediately and updates text.
            clock[0] = 11.10
            wall.paused = True
            wall._update_indicator()
            self.assertEqual(wall.worker.history_stats.call_count, 3)
            self.assertEqual(wall.indicator.configure.call_count, 2)
            self.assertIn("PAUSED", wall.indicator.configure.call_args.kwargs["text"])

    def test_diff_frames_for_recorder_passes_exited_ids_for_1s_same_tab(self):
        rec = hist.FlightRecorder()
        self.addCleanup(rec.close)
        _populate_recorder(rec, count=14, spike_indices=(5,))
        tl = rec.timeline(zoom="high_res")
        before = rec.get_frame(tl[4]["id"], tier="1s", tab="cpu")
        after = rec.get_frame(tl[12]["id"], tier="1s", tab="cpu")
        self.assertTrue(hasattr(rec, "exited_between"))
        with patch.object(rec, "exited_between", wraps=rec.exited_between) as spy_exited, \
                patch.object(hist, "diff_frames", wraps=hist.diff_frames) as spy_diff:
            diff_gui = gui._diff_frames_for_recorder(rec, before, after)
            spy_exited.assert_called_once_with(before["id"], after["id"], "cpu")
            passed_exits = spy_diff.call_args.kwargs["exited_ids"]
            self.assertIsInstance(passed_exits, set)
            self.assertGreater(len(passed_exits), 0)
            self.assertTrue(any(c["pid"] == 300 and c["status"] == "exited" for c in diff_gui["changes"]))
        with patch.object(rec, "exited_between", wraps=rec.exited_between) as spy_exited2:
            diff_cli = gpuwatch._diff_frames_for_recorder(rec, before, after)
            spy_exited2.assert_called_once_with(before["id"], after["id"], "cpu")
            self.assertTrue(any(c["pid"] == 300 and c["status"] == "exited" for c in diff_cli["changes"]))


class CliAndConsoleReplayTests(unittest.TestCase):
    def test_cli_replay_plain_summary_with_spikes_and_diffs(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "spikes.sqlite"
            with hist.FlightRecorder(clip) as rec:
                _populate_recorder(rec, count=14, spike_indices=(5, 11))
            out = io.StringIO()
            console = Console(file=out, width=180, color_system=None)
            rc = gpuwatch.run_replay_plain(str(clip), console, width=180)
            self.assertEqual(rc, 0)
            text = out.getvalue()
            self.assertIn("REPLAY SUMMARY", text)
            self.assertIn("detected spikes (2)", text)
            self.assertIn("builder.exe", text)
            self.assertIn("READ-ONLY HISTORY", text)

    def test_cli_replay_invalid_and_corrupt_files_return_exit_1_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "does-not-exist.sqlite"
            corrupt = Path(tmp) / "corrupt.sqlite"
            corrupt.write_bytes(b"not a valid sqlite file at all")
            for bad in (missing, corrupt):
                out = io.StringIO()
                console = Console(file=out, width=140, color_system=None)
                rc = gpuwatch.run_replay_plain(str(bad), console, width=140)
                self.assertEqual(rc, 1)
                self.assertIn("Could not open replay clip", out.getvalue())

    def test_cli_history_minutes_and_rollup_hours_validation(self):
        invalid_invocations = [
            ["gpuwatch.py", "--history-minutes", "0"],
            ["gpuwatch.py", "--history-minutes", "-5"],
            ["gpuwatch.py", "--history-minutes", "nan"],
            ["gpuwatch.py", "--history-minutes", "inf"],
            ["gpuwatch.py", "--rollup-hours", "-1"],
            ["gpuwatch.py", "--rollup-hours", "nan"],
            ["gpuwatch.py", "--rollup-hours", "inf"],
        ]
        for argv in invalid_invocations:
            with self.subTest(argv=argv), patch.object(sys, "argv", argv), \
                    patch("sys.stderr", new_callable=io.StringIO):
                with self.assertRaises(SystemExit) as ctx:
                    gpuwatch.main()
                self.assertEqual(ctx.exception.code, 2)

    def test_cli_record_path_resolution(self):
        self.assertIsNone(gpuwatch.resolve_record_path(None))
        self.assertEqual(gpuwatch.resolve_record_path(""), hist.default_record_path())
        self.assertEqual(gpuwatch.resolve_record_path(r"C:\temp\custom.sqlite"), r"C:\temp\custom.sqlite")

    def test_console_read_key_decodes_arrow_home_end_and_backtab(self):
        cases = [
            (["\xe0", "\x4b"], "left"),
            (["\xe0", "\x4d"], "right"),
            (["\xe0", "\x47"], "home"),
            (["\xe0", "\x4f"], "end"),
            (["\x00", "\x0f"], "backtab"),
            (["h"], "h"),
        ]
        for seq, expected in cases:
            fake_msvcrt = SimpleNamespace(kbhit=lambda: True, getwch=iter(seq).__next__)
            with self.subTest(expected=expected), patch.dict(sys.modules, {"msvcrt": fake_msvcrt}):
                self.assertEqual(gpuwatch._read_key(), expected)

    def test_console_terminal_key_replay_navigation_zoom_anchor_and_export(self):
        rec = hist.FlightRecorder()
        self.addCleanup(rec.close)
        _populate_recorder(rec, count=14, spike_indices=(5, 11))
        views = {"gpu": runtime.View("vram"), "cpu": runtime.View("cpu")}
        co = Mock(active="cpu", interval=1.0, paused=False, replay_only=False, recorder=rec)
        co.history_stats.side_effect = rec.stats
        co.latest.return_value = {"timestamp": 1766700013.0}
        replay = gpuwatch._TerminalReplay()

        self.assertTrue(gpuwatch._terminal_key("h", co, views, replay))
        self.assertTrue(replay.active)
        self.assertEqual(replay.cursor, 13)

        self.assertTrue(gpuwatch._terminal_key("left", co, views, replay))
        self.assertEqual(replay.cursor, 12)
        self.assertTrue(gpuwatch._terminal_key("right", co, views, replay))
        self.assertEqual(replay.cursor, 13)
        self.assertTrue(gpuwatch._terminal_key("[", co, views, replay))
        self.assertEqual(replay.cursor, 11)
        self.assertTrue(gpuwatch._terminal_key("[", co, views, replay))
        self.assertEqual(replay.cursor, 5)
        self.assertTrue(gpuwatch._terminal_key("]", co, views, replay))
        self.assertEqual(replay.cursor, 11)
        self.assertTrue(gpuwatch._terminal_key("home", co, views, replay))
        self.assertEqual(replay.cursor, 0)
        self.assertTrue(gpuwatch._terminal_key("end", co, views, replay))
        self.assertEqual(replay.cursor, 13)
        self.assertTrue(gpuwatch._terminal_key("m", co, views, replay))
        self.assertEqual(replay.anchor, 13)
        self.assertTrue(gpuwatch._terminal_key("M", co, views, replay))
        self.assertIsNone(replay.anchor)
        self.assertTrue(gpuwatch._terminal_key("z", co, views, replay))
        self.assertEqual(replay.zoom, "high_res")
        self.assertTrue(gpuwatch._terminal_key("s", co, views, replay))
        self.assertEqual(replay.sort, "cpu")
        self.assertTrue(gpuwatch._terminal_key("c", co, views, replay))
        self.assertTrue(replay.detail)

        with tempfile.TemporaryDirectory() as tmp:
            replay.export_clip(co, dest_dir=tmp)
            self.assertIn("Exported clip", replay.status_note)
            exported_files = list(Path(tmp).glob("gpuwatch-clip-*.sqlite"))
            self.assertEqual(len(exported_files), 1)
            with hist.FlightRecorder.open_readonly(exported_files[0]) as check_rec:
                self.assertEqual(check_rec.stats()["frames"], 14)

        self.assertTrue(gpuwatch._terminal_key("h", co, views, replay))
        self.assertFalse(replay.active)
        self.assertFalse(gpuwatch._terminal_key("q", co, views, replay))

    def test_console_escape_exits_replay_without_quitting_except_in_clip_or_live(self):
        rec = hist.FlightRecorder()
        self.addCleanup(rec.close)
        _populate_recorder(rec, count=6, spike_indices=(3,))
        views = {"gpu": runtime.View("vram"), "cpu": runtime.View("cpu")}
        co = Mock(active="cpu", interval=1.0, paused=False, replay_only=False, recorder=rec)
        replay = gpuwatch._TerminalReplay()

        # In live replay: Esc exits replay and returns True (does not quit).
        replay.enter(co)
        self.assertTrue(replay.active)
        self.assertTrue(gpuwatch._terminal_key("\x1b", co, views, replay))
        self.assertFalse(replay.active)

        # In live mode: Esc returns False (quits).
        self.assertFalse(gpuwatch._terminal_key("\x1b", co, views, replay))

        # In replay_only clip mode: Esc returns False (quits).
        clip_co = Mock(active="cpu", interval=1.0, paused=False, replay_only=True, recorder=rec)
        replay.enter(clip_co)
        self.assertFalse(gpuwatch._terminal_key("\x1b", clip_co, views, replay))

    def test_console_replay_only_session_renders_and_exits_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            clip = Path(tmp) / "clip.sqlite"
            with hist.FlightRecorder(clip) as rec:
                _populate_recorder(rec, count=6, spike_indices=(3,))
            args = SimpleNamespace(
                tab="auto", gpu=0, interval=1.0, plain=False, console=True,
                ticks=0, all=False, detail=False, width=180, height=50,
                replay=str(clip), record=None, history_minutes=30.0, rollup_hours=6.0,
            )
            keys = iter(["left", "[", "q"])
            with patch.object(gpuwatch, "Live") as live_cls, \
                    patch.object(gpuwatch, "_read_key", side_effect=lambda: next(keys, "q")):
                rc = gpuwatch.run_terminal(args, Console(file=io.StringIO(), width=180, height=50), gpuwatch)
            self.assertEqual(rc, 0)
            self.assertGreaterEqual(live_cls.return_value.update.call_count, 3)
            live_cls.return_value.stop.assert_called_once()

    def test_no_em_dashes_in_modified_or_created_files(self):
        root = Path(__file__).parent
        for fname in (
            "gpuwatch_runtime.py",
            "gpuwatch_gui.py",
            "gpuwatch.py",
            "README.md",
            "test_gpuwatch_replay_integration.py",
            "test_gpuwatch_replay_render.py",
        ):
            content = (root / fname).read_text(encoding="utf-8")
            self.assertNotIn("\u2014", content, f"Found em dash in {fname}")


if __name__ == "__main__":
    unittest.main()
