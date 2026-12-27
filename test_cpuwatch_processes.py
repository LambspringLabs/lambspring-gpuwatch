"""Synthetic process counters, exact identities and a read-only Windows probe."""

from contextlib import nullcontext
import ctypes as ct
from dataclasses import replace
import os
import sys
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import cpuwatch_processes as p


STAMP = 134427393183811029


def native_record(buffer, offset=0, pid=42, name="worker.exe"):
    image = name.encode("utf-16-le")
    head = p.SYSTEM_PROCESS_INFORMATION.from_buffer(buffer, offset)
    head.UniqueProcessId = pid
    head.CreateTime = STAMP
    head.WorkingSetPrivateSize = 4096
    head.PrivatePageCount = 8192
    head.WorkingSetSize = 12288
    if image:
        head.ImageName.Buffer = ct.addressof(buffer) + offset + 256
        head.ImageName.Length = head.ImageName.MaximumLength = len(image)
        buffer[offset + 256:offset + 256 + len(image)] = image
    return head


@unittest.skipUnless(ct.sizeof(ct.c_void_p) == 8, "modern Windows x64 buffer layout")
class NativeLayoutTests(unittest.TestCase):
    def test_native_layout_and_precision(self):
        spi = p.SYSTEM_PROCESS_INFORMATION
        self.assertEqual(ct.sizeof(spi), 256)
        self.assertEqual(ct.sizeof(p.UNICODE_STRING), 16)
        self.assertEqual(spi.CreateTime.offset, 32)
        self.assertEqual(spi.ImageName.offset, 56)
        self.assertEqual(spi.BasePriority.offset, 72)
        self.assertEqual(spi.UniqueProcessId.offset, 80)
        self.assertEqual(spi.HardFaultCount.offset, 16)
        self.assertEqual(spi.ReadTransferCount.offset, 232)
        self.assertEqual(spi.OtherTransferCount.offset, 248)
        self.assertEqual(ct.sizeof(p.MemoryCountersEx2), 96)
        self.assertEqual(p.filetime_to_unix(STAMP), 1798265718.3811028)
        self.assertNotEqual(p.filetime_to_unix(STAMP), STAMP / 10_000_000 - 11644473600)

    def test_null_name_last_row_and_owned_unicode(self):
        buffer = ct.create_string_buffer(576)
        native_record(buffer, pid=4, name="").NextEntryOffset = 256
        native_record(buffer, 256, name="測定🔎.exe")
        rows = p.parse_processes(buffer, 576)
        ct.memset(buffer, 0, 576)
        self.assertEqual([r.name for r in rows], ["System", "測定🔎.exe"])
        self.assertEqual(rows[1].identity, (42, STAMP))
        self.assertEqual((rows[1].mem, rows[1].ws, rows[1].commit), (4096, 12288, 8192))
        self.assertIsNone(rows[1].priority)

    def test_bad_offsets_sizes_and_strings(self):
        for step in (1, 8, 128, 257, 640, 4000):
            with self.subTest(step=step):
                buffer = ct.create_string_buffer(640)
                native_record(buffer).NextEntryOffset = step
                self.assertRaises(ValueError, p.parse_processes, buffer, 640)
        buffer = ct.create_string_buffer(320)
        for used in (0, 255, 321):
            self.assertRaises(ValueError, p.parse_processes, buffer, used)
        base = ct.addressof(buffer)
        for ptr in (None, base - 4, base + 16, base + 257, base + 312, base + 4096):
            native_record(buffer).ImageName.Buffer = ptr
            self.assertRaises(ValueError, p.parse_processes, buffer, 320)
        for length, maximum in ((1, 4), (6, 4), (4, 7), (4, 128)):
            image = native_record(buffer).ImageName
            image.Length, image.MaximumLength = length, maximum
            self.assertRaises(ValueError, p.parse_processes, buffer, 320)
        native_record(buffer).NumberOfThreads = 1
        self.assertRaises(ValueError, p.parse_processes, buffer, 320)

    def test_bounded_buffer_growth_and_reuse(self):
        sizes = []

        def query(kind, buf, capacity, used):
            self.assertEqual(kind, 5)
            sizes.append(capacity)
            if len(sizes) < 3:
                used._obj.value = capacity + 256
                return 0xC0000004
            native_record(buf)
            used._obj.value = 320
            return 0

        with patch.object(p, "_validate_native") as validate:
            source = p.NativeProcesses(query, initial_size=256)
            self.assertEqual(source.read()[0].pid, 42)
            previous = source.buffer
            source.read()
            self.assertIs(source.buffer, previous)
            self.assertLess(sizes[0], sizes[1])
            self.assertLess(sizes[1], sizes[2])
            validate.assert_called_once()
        with self.assertRaises(ValueError):
            p.NativeProcesses(lambda *_: p._LENGTH_MISMATCH, initial_size=256, max_size=512).read()
        always = Mock(return_value=p._LENGTH_MISMATCH)
        with self.assertRaises(OSError):
            p.NativeProcesses(always, initial_size=256).read()
        self.assertEqual(always.call_count, 6)
        self.assertRaises(OSError, p.NativeProcesses(lambda *_: 0xC0000022).read)

    @unittest.skipUnless(sys.platform == "win32", "read-only self check on Windows")
    def test_windows_current_process(self):
        source = p.NativeProcesses()
        records = source.read()
        self.assertTrue(source.validated)
        own = next(r for r in records if r.pid == os.getpid())
        self.assertEqual(own.filetime, p._times(p._kernel().GetCurrentProcess())[0])
        self.assertEqual(own.created, (own.filetime - 116444736000000000) / 10_000_000)
        observed = p.psutil.Process().create_time()
        self.assertIn(observed, (own.created, float(own.filetime - 116444736000000000) / 10_000_000))
        self.assertTrue(p.matches_filetime(own.filetime, observed))
        self.assertGreater(own.mem, 0)
        self.assertGreaterEqual(own.ws, own.mem)
        self.assertGreater(own.commit, 0)
        self.assertGreater(own.threads, 0)
        modules = p.process_modules(own.pid, own.created, own.filetime)
        self.assertIn("Python", p.runtime_labels("", modules))
        self.assertEqual(p.process_modules(own.pid, own.created, own.filetime + 1), ())


def record(**changes):
    r = p.ProcessRecord(22, "tool.exe", p.filetime_to_unix(STAMP), STAMP,
                        user_ticks=1, kernel_ticks=5, read_bytes=100, write_bytes=200,
                        hard_faults=1, faults=200, mem=500, ws=800, commit=2000)
    return replace(r, **changes)


class CalculationTests(unittest.TestCase):
    def test_elapsed_normalization_and_cumulative_fields(self):
        after = record(user_ticks=70_000_001, kernel_ticks=10_000_005, read_bytes=2100,
                       write_bytes=800, faults=1200, hard_faults=8)
        row = p.process_row(after, record(), 2, 32)
        self.assertEqual((row["cpu"], row["core_cpu"], row["kernel"]), (12.5, 400, 1.5625))
        self.assertEqual((row["read"], row["write"], row["io"]), (1000, 300, 1300))
        self.assertEqual((row["faults"], row["hard"]), (1200, 3.5))
        one_core = p.process_row(record(user_ticks=10_000_001), record(), 1, 32)
        self.assertEqual(one_core["cpu"], 3.125)

    def test_first_reused_reset_and_missing(self):
        for previous, elapsed in ((None, 1), (record(filetime=STAMP + 1), 1), (record(), 0),
                                  (record(), -1), (record(), float("nan"))):
            row = p.process_row(record(), previous, elapsed, 16)
            self.assertTrue(all(row[k] is None for k in ("cpu", "kernel", "io", "read", "write", "hard")))
        row = p.process_row(record(kernel_ticks=4, read_bytes=99, hard_faults=0), record(), 2, 16)
        self.assertTrue(all(row[k] is None for k in ("cpu", "kernel", "read", "io", "hard")))
        self.assertEqual(row["write"], 0)
        missing = record(filetime=None, created=None)
        self.assertIsNone(p.process_row(missing, missing, 1, 16)["cpu"])

    def test_source_change_reprime_and_pid_exit(self):
        reader = Mock()
        reader.read.side_effect = [[record(pid=0), record(pid=4), record()], [record()],
                                   [record()], ValueError("layout")]
        with patch.object(p, "NativeProcesses", return_value=reader), patch.object(p, "CpuProcCache"), \
                patch.object(p, "psutil_processes", return_value=[record(filetime=None)]):
            sampler = p.ProcessSampler(16)
            self.assertEqual([r["pid"] for r in sampler.sample()], [4, 22])
            self.assertEqual(sampler.sample()[0]["cpu"], 0)
            self.assertEqual(set(sampler.previous), {(22, STAMP)})
            sampler.prime()
            self.assertIsNone(sampler.sample()[0]["cpu"])
            self.assertIn("layout", sampler.diagnostic)
            self.assertEqual(sampler.source, "psutil")
            self.assertEqual(sampler.sample()[0]["cpu"], 0)
            self.assertEqual(reader.read.call_count, 4)
            sampler.close()

    def test_psutil_only_uses_known_counters(self):
        proc = Mock(pid=22)
        proc.oneshot.return_value = nullcontext()
        proc.create_time.return_value = 1234.567
        proc.cpu_times.return_value = SimpleNamespace(user=.25, system=.75)
        proc.memory_info.return_value = SimpleNamespace(rss=1000, private=3000, num_page_faults=8)
        proc.io_counters.side_effect = p.psutil.AccessDenied()
        proc.num_handles.side_effect = AttributeError()
        proc.name.return_value = "worker.exe"
        proc.nice.return_value = 32
        with patch.object(p.psutil, "process_iter", return_value=[proc]), \
                patch.object(p.psutil, "_pswindows", None, create=True), patch.object(p.sys, "platform", "win32"):
            row = p.psutil_processes()[0]
        self.assertEqual(row.identity, (22, 1234.567))
        self.assertEqual((row.user_ticks, row.kernel_ticks), (2_500_000, 7_500_000))
        self.assertEqual((row.ws, row.commit, row.priority), (1000, 3000, 32))
        self.assertIsNone(row.mem)
        self.assertIsNone(row.handles)
        self.assertIsNone(row.hard_faults)
        self.assertIsNone(row.read_bytes)


def cache_row(**changes):
    return p.process_row(record(**changes), None, 0, 16)


class EnrichmentTests(unittest.TestCase):
    def test_late_results_discarded_on_exit_or_reuse(self):
        started = threading.Event()
        release = threading.Event()
        updated = threading.Event()

        def enrich(pid, created, filetime):
            if filetime == STAMP:
                started.set()
                release.wait(2)
                return {"cmdline": ("tool", "old")}
            updated.set()
            return {"cmdline": ("tool", "new")}

        with patch.object(p, "_metadata", enrich), patch.object(p.CpuProcCache, "_refresh_services"):
            cache = p.CpuProcCache()
            try:
                old = cache_row()
                cache.populate([old])
                self.assertTrue(started.wait(2))
                new = cache_row(filetime=STAMP + 1)
                cache.populate([new])
                self.assertIsNone(new["e"]["cmdline"])
                release.set()
                self.assertTrue(updated.wait(2))
                self.assertNotIn((22, STAMP), cache._metadata)
                self.assertIsNone(old["e"]["cmdline"])
                cache.populate([])
                self.assertFalse(cache._metadata)
            finally:
                release.set()
                cache.close()
        self.assertFalse(cache._worker.is_alive())

    def test_bounded_queue_and_selective_modules(self):
        cache = p.CpuProcCache()
        try:
            with cache._condition:
                rows = [cache_row(pid=i + 5, mem=(300 + i) * p.MiB) for i in range(400)]
                cache.populate(rows)
                self.assertLessEqual(len(cache._queue), cache.MAX_PENDING)
                self.assertEqual(sum(bool(deep) for _, _, deep in cache._queue), cache.MAX_DEEP)
                self.assertEqual(cache._queue[0][0][0], 404)
                cache.suspend()
                self.assertFalse(cache._queue)
        finally:
            cache.close()

    def test_service_identity_protection_parent_and_detached_entries(self):
        cache = p.CpuProcCache()
        try:
            with cache._condition, patch("cpuwatch_win32.service_pid_map", return_value={22: ("Demo",)}):
                row, parent = cache_row(ppid=21), cache_row(pid=21, filetime=STAMP + 1)
                cache.populate([row, parent])
                cache._refresh_services(cache._active.copy())
                cache._metadata[(22, STAMP)] = (float("inf"), dict(cmdline=("tool", "task"), priority=32))
                cache.populate([row, parent])
                self.assertIsNone(row["e"]["parent"])
                self.assertIn("Service", row["e"]["stack"])
                self.assertIn("Demo", row["e"]["description"])
                self.assertEqual(row["priority"], 32)
                row["e"]["description"] = "mutated"
                other = cache_row(ppid=21)
                cache.populate([other, parent])
                self.assertIn("Demo", other["e"]["description"])
                replacement = cache_row(filetime=STAMP + 2)
                cache.populate([replacement])
                self.assertFalse(replacement["e"]["services"])
                self.assertIsNone(replacement["priority"])
                cache.suspend()
        finally:
            cache.close()

    def test_module_access_denied(self):
        kernel = Mock()
        kernel.OpenProcess.return_value = 0
        with patch.object(p, "_kernel", return_value=kernel), patch.object(p.sys, "platform", "win32"):
            self.assertEqual(p.process_modules(42, 22.0), ())
        kernel.K32EnumProcessModulesEx.assert_not_called()
        kernel.CloseHandle.assert_not_called()


if __name__ == "__main__":
    unittest.main()
