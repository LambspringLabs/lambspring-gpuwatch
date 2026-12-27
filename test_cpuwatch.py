"""Session, sorting, filtering, NVIDIA fallback and CLI tests without hardware."""

import importlib.util
import io
import math
from pathlib import Path
import queue
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from rich.console import Console

import cpuwatch as cpu
import gpuwatch as gpu
import gpuwatch_runtime as runtime


def row(pid, created=1.0, **updates):
    e = dict(pid=pid, created=created, name=f"job{pid}.exe", cmdline=("app.exe", "--work", "batch"),
             exe=r"C:\bin\job.exe", stack=("CUDA",), services=("WorkerSvc",), description="Compile project")
    return dict({"pid": pid, "name": e["name"], "created": created, "e": e}, **updates)


def snapshot(rows=(), **updates):
    return dict({"tab": "cpu", "system": {}, "rows": list(rows), "source": "fixture", "diagnostic": "",
                 "tick_n": 1, "timestamp": time.time(), "sample_ms": 1.0}, **updates)


class Views(unittest.TestCase):
    def test_sort_numeric_nulls_last_ties_by_pid(self):
        for name in ("cpu", "ram", "threads", "handles", "io"):
            key = "mem" if name == "ram" else name
            rows = [row(n, **{key: v}) for n, v in [(9, 45), (3, None), (4, 0), (2, 45)]]
            self.assertEqual([r["pid"] for r in cpu.sorted_rows(rows, name)], [2, 9, 4, 3])
            self.assertEqual(rows[0]["pid"], 9)

    def test_name_pid_and_commit_distinct_from_ram(self):
        rows = [row(11, name="Alpha", mem=10, commit=3), row(3, name="beta", mem=1, commit=100)]
        self.assertEqual(cpu.sorted_rows(rows, "name")[0]["pid"], 11)
        self.assertEqual(cpu.sorted_rows(rows, "ram")[0]["pid"], 11)
        self.assertEqual(cpu.sorted_rows(rows, "pid")[0]["pid"], 3)

    def test_filter_across_all_metadata(self):
        r = row(650)
        for q in ("Job650", "650", "WORK bat", "bin\\job", "cuda", "compile", "workerSVC", ""):
            self.assertTrue(cpu.matches(r, q), q)
        self.assertFalse(cpu.matches(r, "nothing here"))

    def test_idle_and_unknown_are_different(self):
        rows = [row(6, cpu=0, io=0), row(7, cpu=None, io=None), row(8, cpu=0, io=1)]
        state = cpu.CpuState(snapshot(rows), show_all=False)
        self.assertEqual({r["pid"] for r in state.rows}, {7, 8})
        self.assertEqual((state.matched, state.total), (3, 3))

    def test_filter_does_not_mutate_snapshot(self):
        packet = snapshot([row(77), row(88)])
        self.assertEqual(cpu.CpuState(packet, query="77").matched, 1)
        self.assertEqual(len(packet["rows"]), 2)

    def test_filetime_is_exact_even_when_float_rounds(self):
        stamp = 134123456789012340
        a, b = row(222, filetime=stamp), row(222, filetime=stamp + 1)
        self.assertNotEqual(cpu.process_key(a), cpu.process_key(b))
        self.assertEqual(cpu.process_key(row(222)), (222, 1.0))


class Sessions(unittest.TestCase):
    def test_prime_tick_and_close_order(self):
        system = self.enterContext(patch.object(cpu, "SystemCollector")).return_value
        process = self.enterContext(patch.object(cpu, "ProcessSampler")).return_value
        system.logical = 32
        system.sample.side_effect = [{"busy": 45}, {"busy": 89}]
        process.sample.side_effect = [[row(43)], [row(44)]]
        session = cpu.CpuSession().open()
        cpu.ProcessSampler.assert_called_once_with(32)
        session.prime()
        system.prime.assert_called_once()
        process.prime.assert_called_once()
        first, second = session.tick(), session.tick(raw=True)
        system.sample.assert_called_with(raw=True)
        self.assertEqual((first["rows"][0]["pid"], first["system"]["busy"]), (43, 45))
        self.assertEqual((first["tick_n"], second["tick_n"]), (1, 2))
        session.close()
        process.close.assert_called_once()
        system.close.assert_called_once()

    def test_summary_only_four_calls_with_independent_failure(self):
        nv = Mock()
        nv.nvmlDeviceGetTemperature.side_effect = OSError()
        nv.nvmlDeviceGetUtilizationRates.return_value.gpu = 15
        nv.nvmlDeviceGetPowerUsage.return_value = 85500
        nv.nvmlDeviceGetMemoryInfo.return_value = SimpleNamespace(used=70, total=100)
        self.assertEqual(cpu.gpu_summary(nv, 15), dict(temp=None, power=85.5, used=70, total=100, util=15))
        self.assertEqual(len(nv.method_calls), 4)
        nv.nvmlDeviceGetMemoryInfo.assert_called_once_with(15, nv.nvmlMemory_v2)

    def test_summary_falls_back_on_older_nvml_without_reservations(self):
        nv = Mock()
        nv.nvmlDeviceGetMemoryInfo.side_effect = [OSError("v2 unsupported"), SimpleNamespace(used=3, total=8)]
        summary = cpu.gpu_summary(nv, 7)
        self.assertEqual((summary["used"], summary["total"]), (3, 8))
        nv.nvmlDeviceGetMemoryInfo.assert_called_with(7)

    def test_missing_python_binding_import_and_worker_are_recoverable(self):
        spec = importlib.util.spec_from_file_location("no_nvidia", Path(gpu.__file__))
        module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, {"pynvml": None}), patch("ctypes.WinDLL", create=True) as loader:
            spec.loader.exec_module(module)
            self.assertIsNone(module.nv)
            self.assertIn("BoardLimit", module.decode_reasons(0x200))
            loader.assert_not_called()
        worker = runtime.DashboardWorker(module)
        worker.run()
        self.assertIn("nvidia-ml-py", worker.snapshots.get_nowait()["error"])

    def test_empty_driver_and_bad_index_release_nvml(self):
        for count, index in ((0, 0), (1, -1), (1, 1)):
            backend = Mock()
            backend.nv.nvmlDeviceGetCount.return_value = count
            worker = runtime.DashboardWorker(backend, index)
            worker.run()
            self.assertTrue(worker.snapshots.get_nowait()["fatal"])
            backend.Gpu.assert_not_called()
            backend.nv.nvmlShutdown.assert_called_once()

    def test_slow_or_missing_summary_never_initializes_full_collector(self):
        backend = Mock()
        backend.nv.nvmlDeviceGetCount.return_value = 0
        worker = runtime._SummaryWorker(backend)
        worker.run()
        self.assertTrue(worker.snapshots.get_nowait()["fatal"])
        backend.Gpu.assert_not_called()
        backend.Pdh.assert_not_called()
        backend.nv.nvmlShutdown.assert_called_once()

    def test_cpu_initialization_error_releases_collector(self):
        with patch.object(runtime, "CpuSession") as factory:
            factory.return_value.open.side_effect = RuntimeError("open")
            worker = runtime._CpuWorker(None)
            worker.run()
            self.assertIn("open", worker.snapshots.get_nowait()["error"])
            factory.return_value.close.assert_called_once()


class FakeWorker:
    def __init__(self, *args):
        self.snapshots = queue.Queue(maxsize=1)
        self.start = Mock()
        self.close = Mock()
        self.join = Mock()
        self.set_interval = Mock()

    def is_alive(self):
        return not self.close.called


class Coordinator(unittest.TestCase):
    def setUp(self):
        for name in ("DashboardWorker", "_CpuWorker", "_SummaryWorker"):
            self.enterContext(patch.object(runtime, name, FakeWorker))
        self.co = runtime.DashboardCoordinator(Mock())
        self.addCleanup(self.co.close)

    def send(self, name, **packet):
        self.co._workers[name].snapshots.put_nowait(packet)
        return self.co.poll()

    def test_default_gpu_first_and_hidden_sessions_stopped(self):
        gpu_worker = self.co._workers["gpu"]
        self.assertEqual(self.send("gpu", rows=[])["tab"], "gpu")
        self.co.select_tab("cpu")
        gpu_worker.close.assert_called_once()
        self.assertEqual(set(self.co._workers), {"cpu", "summary"})
        cpu_worker = self.co._workers["cpu"]
        self.send("summary", gpu={"used": 32}, timestamp=time.time())
        self.assertEqual(self.send("cpu", rows=[])["gpu"]["used"], 32)
        self.co.select_tab("gpu")
        cpu_worker.close.assert_called_once()
        self.assertEqual(set(self.co._workers), {"gpu"})

    def test_auto_fallback_is_sticky_until_manual_retry(self):
        self.assertIsNone(self.send("gpu", fatal=True, error="No device"))
        self.assertEqual(self.co.active, "cpu")
        self.assertEqual(set(self.co._workers), {"cpu"})
        self.send("cpu", rows=[])
        saved = self.co.latest()
        self.co.select_tab("gpu")
        self.assertFalse(self.co._workers)
        self.assertEqual(self.co.errors["gpu"], "No device")
        self.co.retry()
        self.assertNotIn("gpu", self.co.errors)
        self.assertEqual(self.send("gpu", rows=[])["tab"], "gpu")
        self.assertIs(self.co.latest("cpu"), saved)

    def test_failure_after_success_can_be_retried(self):
        self.send("gpu", rows=[])
        self.assertTrue(self.send("gpu", fatal=True, error="device lost")["fatal"])
        self.assertIsNone(self.co.latest())
        self.co.retry()
        self.assertEqual(self.send("gpu", rows=[])["tick_n"], 2)

    def test_late_packets_from_previous_generation_ignored(self):
        old = self.co._workers["gpu"]
        self.co.select_tab("cpu")
        self.co.select_tab("gpu")
        old.snapshots.put({"fatal": True, "error": "late"})
        self.assertIsNone(self.co.poll())
        self.assertFalse(self.co.errors)

    def test_pause_retains_views_and_restarts_with_fresh_baseline(self):
        before = self.send("gpu", rows=[])
        self.co.set_paused(True)
        self.assertFalse(self.co._workers)
        self.assertIs(self.co.latest(), before)
        self.co.select_tab("cpu")
        self.co.set_raw(True)
        self.assertFalse(self.co._workers)
        self.co.set_paused(False)
        worker = self.co._workers["cpu"]
        self.assertTrue(worker.raw)
        self.co.set_interval(0.5)
        worker.set_interval.assert_called_once_with(0.5)
        for invalid in (math.inf, math.nan, 0, -1):
            with self.assertRaises(ValueError):
                self.co.set_interval(invalid)

    def test_summary_failure_does_not_kill_cpu(self):
        self.co.select_tab("cpu")
        current = self.co._workers["cpu"]
        self.send("summary", fatal=True, error="driver missing")
        self.assertEqual(self.send("cpu", rows=[])["gpu_error"], "driver missing")
        self.co.retry("gpu")
        self.assertIs(self.co._workers["cpu"], current)
        current.close.assert_not_called()


class Terminal(unittest.TestCase):
    def test_no_driver_plain_fallback_exact_frames_and_no_input(self):
        for tab in ("auto", "gpu", "cpu"):
            args = SimpleNamespace(tab=tab, gpu=0, interval=.01, plain=True, ticks=3, all=False, detail=False)
            out = io.StringIO()
            with patch.object(runtime, "CpuSession") as session, patch("builtins.input") as prompt:
                session.return_value.tick.side_effect = lambda raw: snapshot()
                self.assertEqual(gpu.run_terminal(args, Console(file=out, width=200), SimpleNamespace(nv=None)), 0)
                self.assertEqual(out.getvalue().count(" tick "), 3)
                self.assertIn("NVIDIA monitoring unavailable", out.getvalue())
                prompt.assert_not_called()
                session.return_value.close.assert_called_once()

    def test_live_ticks_one_updates_once(self):
        args = SimpleNamespace(tab="cpu", gpu=0, interval=1, plain=False, ticks=1, all=False, detail=False)
        with patch.object(gpu, "Live") as live, patch.object(gpu, "_read_key", return_value=None), \
                patch.object(runtime, "CpuSession") as session:
            session.return_value.tick.return_value = snapshot()
            gpu.run_terminal(args, Console(file=io.StringIO()), SimpleNamespace(nv=None))
            live.return_value.update.assert_called_once()
            live.return_value.stop.assert_called_once()
            session.return_value.tick.assert_called_once()

    def test_console_tab_state(self):
        views = {"gpu": runtime.View("vram"), "cpu": runtime.View("cpu")}
        coordinator = Mock(active="gpu", interval=1)
        coordinator.select_tab.side_effect = lambda t: setattr(coordinator, "active", t)
        for key in ("2", "s", "c", "d", "\t", "s", "backtab"):
            self.assertTrue(gpu._terminal_key(key, coordinator, views))
        self.assertEqual(coordinator.active, "cpu")
        self.assertEqual(views["gpu"].sort, "gpu")
        self.assertEqual(views["cpu"].sort, "ram")
        self.assertTrue(views["cpu"].raw and views["cpu"].detail)
        self.assertFalse(views["gpu"].raw or views["gpu"].detail)
        self.assertFalse(gpu._terminal_key("q", coordinator, views))
