"""Regression tests for attribution and process identity; no GPU access required.

Run with: python -m unittest -v test_gpuwatch
"""
import contextlib
import importlib.util
import io
import types
import unittest
from pathlib import Path
from unittest import mock

import pynvml


# Loading the monitor must not initialize NVML or touch the Windows PDH API.
_spec = importlib.util.spec_from_file_location("gpuwatch_under_test", Path(__file__).with_name("gpuwatch.py"))
gpuwatch = importlib.util.module_from_spec(_spec)
with mock.patch("ctypes.WinDLL", create=True), mock.patch.object(pynvml, "nvmlInit") as _init:
    _spec.loader.exec_module(gpuwatch)
    assert not _init.called


NVIDIA_LUID = "luid_0x00000000_0x00000101"
INTEGRATED_LUID = "luid_0x00000000_0x00000202"


def process_counter(pid, luid=NVIDIA_LUID, engine=None, engine_type=None):
    name = f"pid_{pid}_{luid}_phys_0"
    if engine is not None:
        name += f"_eng_{engine}_engtype_{engine_type}"
    return name


def adapter(luid=NVIDIA_LUID, name="NVIDIA Test GPU", bus=1, dev=0):
    return {"luid": luid, "name": name, "bus": bus, "dev": dev, "fn": 0}


class FakePdh:
    def __init__(self, counters=None):
        self.counters = counters or {}
        self.err = {}

    def collect(self):
        return 0

    def array(self, key):
        return self.counters.get(key, [])


class FakeProcCache:
    def __init__(self):
        self.seen = []

    def tick(self, pids):
        self.seen = list(pids)

    def get(self, pid, **kwargs):
        return {"pid": pid, "name": f"test-{pid}.exe", "cpu": None, "stack": [], "cmdline": []}


class ConsoleModeTests(unittest.TestCase):
    def setUp(self):
        self.kernel = mock.Mock()
        self.kernel.GetStdHandle.return_value = 0x1234567812345678
        self.kernel.SetConsoleMode.return_value = 1
        self.mode = 0x0002  # Preserve WRAP_AT_EOL_OUTPUT when enabling VT.

        def read_mode(handle, mode_pointer):
            mode_pointer._obj.value = self.mode
            return 1

        self.kernel.GetConsoleMode.side_effect = read_mode
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.loader = self.stack.enter_context(mock.patch.object(gpuwatch.ctypes, "WinDLL", return_value=self.kernel))
        self.stack.enter_context(mock.patch.object(gpuwatch.os, "name", "nt"))
        self.stdout = self.stack.enter_context(mock.patch.object(gpuwatch.sys, "stdout"))
        self.stdout.isatty.return_value = True

    def test_enables_vt_preserving_flags_and_pointer_sized_handle(self):
        self.assertTrue(gpuwatch.enable_console_vt())
        self.kernel.SetConsoleMode.assert_called_once_with(0x1234567812345678, 0x0007)
        self.assertIs(self.kernel.GetStdHandle.restype, gpuwatch.wt.HANDLE)
        self.assertEqual(self.kernel.GetConsoleMode.argtypes,
                         [gpuwatch.wt.HANDLE, gpuwatch.POINTER(gpuwatch.wt.DWORD)])
        self.assertEqual(self.kernel.SetConsoleMode.argtypes, [gpuwatch.wt.HANDLE, gpuwatch.wt.DWORD])

    def test_already_enabled_console_needs_no_write(self):
        self.mode = 0x0007
        self.assertTrue(gpuwatch.enable_console_vt())
        self.kernel.SetConsoleMode.assert_not_called()

    def test_redirected_stdout_does_not_touch_console(self):
        self.stdout.isatty.return_value = False
        self.assertFalse(gpuwatch.enable_console_vt())
        self.loader.assert_not_called()

    def test_windowed_executable_without_stdout_does_not_touch_console(self):
        with mock.patch.object(gpuwatch.sys, "stdout", None):
            self.assertFalse(gpuwatch.enable_console_vt())
        self.loader.assert_not_called()

    def test_invalid_console_handles_do_not_change_mode(self):
        for handle in (None, 0, gpuwatch.c_void_p(-1).value):
            with self.subTest(handle=handle):
                self.kernel.GetStdHandle.return_value = handle
                self.assertFalse(gpuwatch.enable_console_vt())
        self.kernel.GetConsoleMode.assert_not_called()
        self.kernel.SetConsoleMode.assert_not_called()

    def test_unavailable_console_mode_does_not_change_handle(self):
        self.kernel.GetConsoleMode.side_effect = None
        self.kernel.GetConsoleMode.return_value = 0
        self.assertFalse(gpuwatch.enable_console_vt())
        self.kernel.SetConsoleMode.assert_not_called()

    def test_mode_change_failure_leaves_legacy_fallback_available(self):
        self.kernel.SetConsoleMode.return_value = 0
        self.assertFalse(gpuwatch.enable_console_vt())


class RedirectedOutputTests(unittest.TestCase):
    ORIGINAL = 0x1234567812345678
    DUPLICATE = 0x2345678923456789

    def setUp(self):
        self.kernel = mock.Mock()
        self.kernel.GetCurrentProcess.return_value = 0xffffffffffffffff
        self.kernel.GetStdHandle.side_effect = lambda handle_id: self.ORIGINAL if handle_id == -11 else None
        self.kernel.GetFileType.return_value = 3

        def duplicate_handle(source_process, handle, target_process, target, access, inherit, options):
            target._obj.value = self.DUPLICATE
            return 1

        self.kernel.DuplicateHandle.side_effect = duplicate_handle
        self.stream = io.StringIO()
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        self.loader = self.stack.enter_context(mock.patch.object(gpuwatch.ctypes, "WinDLL", return_value=self.kernel))
        self.stack.enter_context(mock.patch.object(gpuwatch.os, "name", "nt"))
        self.stack.enter_context(mock.patch.object(gpuwatch.sys, "stdout", None))
        self.stack.enter_context(mock.patch.object(gpuwatch.sys, "stderr", None))
        self.open_handle = self.stack.enter_context(mock.patch("msvcrt.open_osfhandle", return_value=42))
        self.fdopen = self.stack.enter_context(mock.patch.object(gpuwatch.os, "fdopen", return_value=self.stream))
        self.close_fd = self.stack.enter_context(mock.patch.object(gpuwatch.os, "close"))

    def test_pipe_and_disk_stdout_use_owned_duplicate_and_utf8_stream(self):
        for file_type in (1, 3):
            with self.subTest(file_type=file_type):
                gpuwatch.sys.stdout = None
                self.kernel.GetFileType.return_value = file_type
                self.assertTrue(gpuwatch.restore_redirected_output())
                self.assertIs(gpuwatch.sys.stdout, self.stream)
        self.open_handle.assert_called_with(self.DUPLICATE, gpuwatch.os.O_WRONLY | gpuwatch.os.O_BINARY)
        self.fdopen.assert_called_with(42, "w", encoding="utf-8", errors="replace", buffering=1)
        self.kernel.DuplicateHandle.assert_called_with(0xffffffffffffffff, self.ORIGINAL,
                                                       0xffffffffffffffff, mock.ANY, 0, False, 2)
        self.assertIs(self.kernel.GetStdHandle.restype, gpuwatch.wt.HANDLE)
        self.assertEqual(self.kernel.DuplicateHandle.argtypes[1], gpuwatch.wt.HANDLE)
        self.kernel.CloseHandle.assert_not_called()
        self.close_fd.assert_not_called()
        self.stream.write("GPU \u0394")
        self.assertEqual(self.stream.getvalue(), "GPU \u0394")

    def test_redirected_stderr_is_restored_independently_of_existing_stdout(self):
        existing = gpuwatch.sys.stdout = io.StringIO()
        self.kernel.GetStdHandle.side_effect = lambda handle_id: self.ORIGINAL if handle_id == -12 else None
        self.assertTrue(gpuwatch.restore_redirected_output())
        self.assertIs(gpuwatch.sys.stdout, existing)
        self.assertIs(gpuwatch.sys.stderr, self.stream)
        self.kernel.GetStdHandle.assert_called_once_with(-12)

    def test_existing_python_streams_are_not_replaced(self):
        gpuwatch.sys.stdout = io.StringIO()
        gpuwatch.sys.stderr = io.StringIO()
        self.assertTrue(gpuwatch.restore_redirected_output())
        self.loader.assert_not_called()

    def test_console_handles_remain_available_for_attach_console_fallback(self):
        self.kernel.GetFileType.return_value = 2  # FILE_TYPE_CHAR
        self.assertFalse(gpuwatch.restore_redirected_output())
        self.assertIsNone(gpuwatch.sys.stdout)
        self.kernel.DuplicateHandle.assert_not_called()

    def test_invalid_handles_are_ignored(self):
        for handle in (None, 0, gpuwatch.c_void_p(-1).value):
            with self.subTest(handle=handle):
                self.kernel.GetStdHandle.side_effect = None
                self.kernel.GetStdHandle.return_value = handle
                self.assertFalse(gpuwatch.restore_redirected_output())
        self.kernel.GetFileType.assert_not_called()
        self.kernel.DuplicateHandle.assert_not_called()

    def test_duplicate_failure_does_not_own_or_close_original_handle(self):
        self.kernel.DuplicateHandle.side_effect = None
        self.kernel.DuplicateHandle.return_value = 0
        self.assertFalse(gpuwatch.restore_redirected_output())
        self.open_handle.assert_not_called()
        self.kernel.CloseHandle.assert_not_called()
        self.close_fd.assert_not_called()

    def test_crt_conversion_failure_closes_only_duplicate_handle(self):
        self.open_handle.side_effect = OSError("Unable to open handle")
        self.assertFalse(gpuwatch.restore_redirected_output())
        self.kernel.CloseHandle.assert_called_once_with(self.DUPLICATE)
        self.close_fd.assert_not_called()

    def test_python_stream_failure_closes_owned_descriptor(self):
        self.fdopen.side_effect = OSError("Unable to wrap descriptor")
        self.assertFalse(gpuwatch.restore_redirected_output())
        self.close_fd.assert_called_once_with(42)
        self.kernel.CloseHandle.assert_not_called()


class AttributionTests(unittest.TestCase):
    def make_state(self, adapters=None, counters=None, static=None, compute_pids=None):
        sample = {
            "mem_total": 16 * 1024 ** 3, "mem_used": 2 * 1024 ** 3,
            "mem_free": 14 * 1024 ** 3, "mem_reserved": 0,
            "compute_pids": compute_pids or {}, "graphics_pids": {}, "proc_util": {},
        }
        gpu = types.SimpleNamespace(
            static=static if static is not None else {"name": "NVIDIA Test GPU", "bus": 1, "dev": 0, "domain": 0},
            sample=lambda: sample,
        )
        ai = types.SimpleNamespace(ollama=[], lms=[], ollama_version=None, ollama_err=None, lms_err=None)
        pcache = FakeProcCache()
        with mock.patch.object(gpuwatch, "enum_adapters", return_value=adapters if adapters is not None else [adapter()]):
            state = gpuwatch.State(gpu, FakePdh(counters), pcache, ai)
        return state

    def test_same_type_engines_use_busiest_engine(self):
        state = self.make_state(counters={"eng": [
            (process_counter(101, engine=0, engine_type="Compute_0"), 70.0),
            (process_counter(101, engine=1, engine_type="Compute_1"), 70.0),
            (process_counter(101, engine=2, engine_type="Copy"), 40.0),
        ]})
        state.tick()
        row, = state.rows
        self.assertEqual(row["eng"], {"Compute": 70.0, "Copy": 40.0})
        self.assertEqual(row["gpu"], 70.0)

    def test_matching_adapter_excludes_integrated_process_counters(self):
        discrete = process_counter(101)
        integrated = process_counter(101, INTEGRATED_LUID)
        integrated_only = process_counter(202, INTEGRATED_LUID)
        state = self.make_state(
            adapters=[adapter(), adapter(INTEGRATED_LUID, "AMD integrated", bus=2)],
            counters={
                "pmem_local": [(discrete, 64 * gpuwatch.MiB), (integrated, 256 * gpuwatch.MiB),
                               (integrated_only, 512 * gpuwatch.MiB)],
                "pmem_ded": [(discrete, 80 * gpuwatch.MiB), (integrated, 300 * gpuwatch.MiB)],
                "pmem_sh": [(discrete, gpuwatch.MiB), (integrated, 32 * gpuwatch.MiB)],
                "eng": [(process_counter(101, engine=0, engine_type="Compute"), 25.0),
                        (process_counter(101, INTEGRATED_LUID, engine=0, engine_type="Compute"), 90.0),
                        (process_counter(202, INTEGRATED_LUID, engine=0, engine_type="3D"), 99.0)],
            },
        )
        state.tick()
        self.assertEqual(state.nv_luid, NVIDIA_LUID)
        row, = state.rows
        self.assertEqual(row["pid"], 101)
        self.assertEqual(row["local"], 64 * gpuwatch.MiB)
        self.assertEqual(row["ded"], 80 * gpuwatch.MiB)
        self.assertEqual(row["sh"], gpuwatch.MiB)
        self.assertEqual(row["gpu"], 25.0)
        self.assertEqual(state.ded_sum, 64 * gpuwatch.MiB)
        self.assertEqual(state.sh_sum, gpuwatch.MiB)
        self.assertEqual(state.pcache.seen, [101])

    def unmatched_state(self, adapters):
        counters = {key: [(process_counter(202), 128 * gpuwatch.MiB),
                          (process_counter(101, INTEGRATED_LUID), 256 * gpuwatch.MiB)]
                    for key in ("pmem_local", "pmem_ded", "pmem_sh", "pmem_commit", "pmem_nonlocal")}
        counters["eng"] = [(process_counter(202, engine=0, engine_type="3D"), 99.0)]
        counters["amem_ded"] = [(f"{NVIDIA_LUID}_phys_0", 128 * gpuwatch.MiB)]
        return self.make_state(adapters=adapters, counters=counters, compute_pids={101: 48 * gpuwatch.MiB})

    def assert_unavailable_attribution(self, state):
        state.tick()
        self.assertIsNone(state.nv_luid)
        row, = state.rows
        self.assertEqual(row["pid"], 101)
        for field in ("local", "ded", "sh", "commit", "nonlocal", "gpu"):
            with self.subTest(field=field):
                self.assertIsNone(row[field])
        self.assertEqual(row["eng"], {})
        self.assertTrue(row["cuda"])
        self.assertEqual(row["nvml_mem"], 48 * gpuwatch.MiB)
        self.assertIsNone(state.ded_sum)
        self.assertIsNone(state.sh_sum)
        self.assertEqual(state.pcache.seen, [101])

    def test_failed_pci_match_does_not_fall_back_to_nvidia_name(self):
        self.assert_unavailable_attribution(self.unmatched_state([adapter(bus=7)]))

    def test_missing_device_address_does_not_match_unknown_device(self):
        state = self.make_state(adapters=[adapter(dev=None)],
                                static={"name": "NVIDIA Test GPU", "bus": 1, "dev": None},
                                compute_pids={101: 48 * gpuwatch.MiB})
        self.assert_unavailable_attribution(state)

    def test_ambiguous_pci_match_leaves_attribution_unavailable(self):
        self.assert_unavailable_attribution(self.unmatched_state([
            adapter(), adapter(INTEGRATED_LUID, "Second NVIDIA GPU", bus=1, dev=0),
        ]))

    def test_unavailable_rows_can_be_sorted_and_rendered_at_both_widths(self):
        state = self.unmatched_state([adapter(bus=7)])
        ram = types.SimpleNamespace(used=8 * 1024 ** 3, total=32 * 1024 ** 3, percent=25)
        for sort in gpuwatch.SORTS:
            state.sort = sort
            state.tick()
            for width in (160, 210):
                with self.subTest(sort=sort, width=width), \
                        mock.patch.object(gpuwatch.psutil, "virtual_memory", return_value=ram), \
                        mock.patch.object(gpuwatch.psutil, "cpu_percent", return_value=0):
                    output = io.StringIO()
                    console = gpuwatch.Console(file=output, width=width, color_system=None)
                    console.print(gpuwatch.render_memory(state, width))
                    console.print(gpuwatch.render_procs(state, width, 10))
                    footer = gpuwatch.render_footer(state)
                    self.assertIn("GPU adapter mapping unavailable", footer.plain)
                    self.assertIn("process memory and engine usage unavailable", footer.plain)
                    frame = output.getvalue()
                    self.assertIn("process VRAM attribution unavailable", frame)
                    self.assertRegex(frame, r"101\s+test-101\.exe\s+-\s+-\s+-")


class FakeProcess:
    """Enough psutil behavior to swap a process while retaining its PID."""
    def __init__(self, pid, created, name, cpu=0):
        self.pid, self.created, self.process_name = pid, created, name
        self.cpu = cpu
        self.running = True
        self.cpu_calls = 0

    def oneshot(self):
        return contextlib.nullcontext()

    def create_time(self):
        return self.created

    def is_running(self):
        return self.running

    def name(self):
        return self.process_name

    def exe(self):
        return "C:\\apps\\" + self.process_name

    def cmdline(self):
        return [self.process_name, "--task", str(self.created)]

    def cpu_percent(self):
        self.cpu_calls += 1
        return self.cpu

    def memory_info(self):
        return types.SimpleNamespace(rss=self.created * 1024)

    def memory_maps(self, grouped=True):
        return []

    def cwd(self):
        return f"C:\\work\\{self.created}"


class ProcessIdentityTests(unittest.TestCase):
    def setUp(self):
        # Suppress only the background scanner; metadata and CPU updates still run normally.
        self.thread = mock.patch.object(gpuwatch.threading.Thread, "start")
        self.thread.start()
        self.addCleanup(self.thread.stop)
        self.clock = mock.patch.object(gpuwatch.time, "time", return_value=1000.0)
        self.now = self.clock.start()
        self.addCleanup(self.clock.stop)
        self.current = {}
        self.factory = mock.patch.object(gpuwatch.psutil, "Process", side_effect=lambda pid: self.current[pid])
        self.factory.start()
        self.addCleanup(self.factory.stop)
        self.ppids = mock.patch.object(gpuwatch.psutil, "_pswindows", types.SimpleNamespace(ppid_map=lambda: {}), create=True)
        self.ppids.start()
        self.addCleanup(self.ppids.stop)
        self.cache = gpuwatch.ProcCache()

    def test_reused_pid_refreshes_metadata_and_cpu_baseline(self):
        old = self.current[101] = FakeProcess(101, 10, "old.exe", cpu=800)
        self.cache.tick([101])
        self.now.return_value = 1001.0
        self.cache.tick([101])
        before = self.cache.get(101)
        self.assertEqual(before["name"], "old.exe")
        self.assertIsNotNone(before["cpu"])
        before.update(stack=["CUDA"], cwd="C:\\old", parent="old-parent.exe", denied=True)

        old.running = False
        new = self.current[101] = FakeProcess(101, 20, "new.exe", cpu=0)
        self.now.return_value = 1002.0
        self.cache.tick([101])
        after = self.cache.get(101)
        self.assertEqual(after["name"], "new.exe")
        self.assertEqual(after["created"], 20)
        self.assertEqual(after["exe"], "C:\\apps\\new.exe")
        self.assertEqual(after["cmdline"], ["new.exe", "--task", "20"])
        self.assertIs(after["proc"], new)
        self.assertIsNone(after["cpu"])
        self.assertEqual(new.cpu_calls, 1)
        self.assertIsNone(after["stack"])
        self.assertIsNone(after["cwd"])
        self.assertIsNone(after["parent"])
        self.assertFalse(after["denied"])

        self.now.return_value = 1003.0
        new.cpu = 40 * gpuwatch.NCPU
        self.cache.tick([101])
        self.assertEqual(self.cache.get(101)["cpu"], 40.0)

    def test_exited_cached_pid_can_become_a_new_process(self):
        with mock.patch.object(gpuwatch.psutil, "Process", side_effect=gpuwatch.psutil.NoSuchProcess(303)):
            exited = self.cache.get(303)
        self.assertTrue(exited["gone"])
        self.current[303] = FakeProcess(303, 30, "replacement.exe")
        self.cache.tick([303])
        replacement = self.cache.get(303)
        self.assertFalse(replacement["gone"])
        self.assertEqual(replacement["name"], "replacement.exe")
        self.assertEqual(replacement["created"], 30)

    def test_process_returning_after_absence_gets_a_fresh_baseline(self):
        self.current[101] = FakeProcess(101, 10, "first.exe", cpu=800)
        self.cache.tick([101])
        self.now.return_value = 1001.0
        self.cache.tick([101])
        self.assertIsNotNone(self.cache.get(101)["cpu"])

        self.cache.tick([])
        replacement = self.current[101] = FakeProcess(101, 20, "second.exe")
        self.now.return_value = 1002.0
        self.cache.tick([101])
        entry = self.cache.get(101)
        self.assertEqual(entry["name"], "second.exe")
        self.assertIsNone(entry["cpu"])
        self.assertEqual(replacement.cpu_calls, 1)

    def test_protected_identity_failure_keeps_existing_metadata(self):
        process = self.current[101] = FakeProcess(101, 10, "protected.exe")
        self.cache.tick([101])
        before = self.cache.get(101)
        with mock.patch.object(process, "is_running", side_effect=gpuwatch.psutil.AccessDenied(101)):
            self.now.return_value = 1001.0
            self.cache.tick([101])
            after = self.cache.get(101)
        self.assertEqual(after["name"], "protected.exe")
        self.assertEqual(after["created"], 10)
        self.assertIs(after["proc"], before["proc"])

    def test_missing_psutil_identity_timestamp_uses_fresh_creation_time(self):
        old = self.current[101] = FakeProcess(101, 10, "old-protected.exe", cpu=800)
        old._ident = (101, None)
        self.cache.tick([101])
        self.now.return_value = 1001.0
        self.cache.tick([101])
        self.assertIsNotNone(self.cache.get(101)["cpu"])

        replacement = self.current[101] = FakeProcess(101, 20, "new-protected.exe")
        replacement._ident = (101, None)
        # Windows can report this cached process as running without a reliable identity timestamp.
        self.assertTrue(old.is_running())
        self.now.return_value = 1002.0
        self.cache.tick([101])
        entry = self.cache.get(101)
        self.assertEqual(entry["name"], "new-protected.exe")
        self.assertEqual(entry["created"], 20)
        self.assertEqual(entry["cmdline"], ["new-protected.exe", "--task", "20"])
        self.assertIs(entry["proc"], replacement)
        self.assertIsNone(entry["cpu"])
        self.assertEqual(replacement.cpu_calls, 1)

    def test_in_flight_scan_cannot_publish_metadata_for_reused_pid(self):
        old = self.current[101] = FakeProcess(101, 10, "old.exe")
        self.cache.tick([101])
        original_entry = self.cache.get(101)
        replacement = FakeProcess(101, 20, "new.exe")

        def replace_during_scan(grouped=True):
            old.running = False
            self.current[101] = replacement
            self.now.return_value = 1001.0
            self.cache.tick([101])
            return [types.SimpleNamespace(path="C:\\old\\torch_cuda.dll")]

        # Drive the actual scan synchronously, switching identity at the expensive OS query.
        with mock.patch.object(old, "memory_maps", side_effect=replace_during_scan):
            self.assertFalse(self.cache._scan(101, original_entry))
        entry = self.cache.get(101)
        self.assertEqual(entry["name"], "new.exe")
        self.assertIs(entry["proc"], replacement)
        self.assertIsNone(entry["stack"])
        self.assertIsNone(entry["cwd"])
        self.assertIsNone(entry["cpu"])
        self.assertEqual(replacement.cpu_calls, 1)

        self.assertTrue(self.cache._scan(101, entry))
        self.assertEqual(self.cache.get(101)["stack"], [])
        self.assertEqual(self.cache.get(101)["cwd"], "C:\\work\\20")


if __name__ == "__main__":
    unittest.main()
