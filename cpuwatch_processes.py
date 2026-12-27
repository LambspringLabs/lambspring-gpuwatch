"""CPUWatch process accounting. No driver, DLL or worker is opened at import."""

from collections import deque
import ctypes as ct
from dataclasses import dataclass
from functools import lru_cache
import math
import os
import sys
import threading
import time

import psutil

from gpuwatch_shared import MiB, describe, filetime_to_unix, matches_filetime, redact_summary, runtime_labels


_U32, _I64, _U64, _SIZE, _PTR = ct.c_uint32, ct.c_int64, ct.c_uint64, ct.c_size_t, ct.c_void_p
_TICKS = 10_000_000
_PROCESS_INFO = 5
_LENGTH_MISMATCH = ct.c_int32(0xC0000004).value


class UNICODE_STRING(ct.Structure):
    _fields_ = [("Length", ct.c_uint16), ("MaximumLength", ct.c_uint16), ("Buffer", _PTR)]


class SYSTEM_PROCESS_INFORMATION(ct.Structure):
    """Modern x64 fixed prefix. Follow NextEntryOffset over the thread array."""
    _fields_ = [
        ("NextEntryOffset", _U32), ("NumberOfThreads", _U32),
        ("WorkingSetPrivateSize", _I64), ("HardFaultCount", _U32),
        ("NumberOfThreadsHighWatermark", _U32), ("CycleTime", _U64),
        ("CreateTime", _I64), ("UserTime", _I64), ("KernelTime", _I64),
        ("ImageName", UNICODE_STRING), ("BasePriority", ct.c_int32),
        ("UniqueProcessId", _PTR), ("InheritedFromUniqueProcessId", _PTR),
        ("HandleCount", _U32), ("SessionId", _U32), ("UniqueProcessKey", _SIZE),
        ("PeakVirtualSize", _SIZE), ("VirtualSize", _SIZE), ("PageFaultCount", _U32),
        ("PeakWorkingSetSize", _SIZE), ("WorkingSetSize", _SIZE),
        ("QuotaPeakPagedPoolUsage", _SIZE), ("QuotaPagedPoolUsage", _SIZE),
        ("QuotaPeakNonPagedPoolUsage", _SIZE), ("QuotaNonPagedPoolUsage", _SIZE),
        ("PagefileUsage", _SIZE), ("PeakPagefileUsage", _SIZE), ("PrivatePageCount", _SIZE),
        ("ReadOperationCount", _I64), ("WriteOperationCount", _I64), ("OtherOperationCount", _I64),
        ("ReadTransferCount", _I64), ("WriteTransferCount", _I64), ("OtherTransferCount", _I64),
    ]


def validate_layout():
    offsets = {"CreateTime": 32, "ImageName": 56, "UniqueProcessId": 80, "HandleCount": 96,
               "PageFaultCount": 128, "WorkingSetSize": 144, "PrivatePageCount": 200,
               "ReadTransferCount": 232, "OtherTransferCount": 248}
    if (ct.sizeof(_PTR) != 8 or ct.sizeof(SYSTEM_PROCESS_INFORMATION) != 256
            or any(getattr(SYSTEM_PROCESS_INFORMATION, k).offset != v for k, v in offsets.items())):
        raise ValueError("unsupported SYSTEM_PROCESS_INFORMATION layout")


@dataclass(slots=True)
class ProcessRecord:
    pid: int
    name: str
    created: float | None
    filetime: int | None = None
    ppid: int | None = None
    user_ticks: int | None = None
    kernel_ticks: int | None = None
    mem: int | None = None
    ws: int | None = None
    commit: int | None = None
    threads: int | None = None
    handles: int | None = None
    faults: int | None = None
    hard_faults: int | None = None
    read_bytes: int | None = None
    write_bytes: int | None = None
    other_bytes: int | None = None
    base_priority: int | None = None
    priority: int | None = None
    session_id: int | None = None

    @property
    def identity(self):
        return self.pid, self.filetime or self.created


def parse_processes(buffer, used):
    """Read a counted Windows buffer without following untrusted pointers."""
    validate_layout()
    if not 256 <= used <= ct.sizeof(buffer):
        raise ValueError("invalid process buffer size")
    base = ct.addressof(buffer)
    offset = 0
    records = []
    while True:
        header = SYSTEM_PROCESS_INFORMATION.from_buffer(buffer, offset)
        step = header.NextEntryOffset
        end = offset + step if step else used
        if step and (step % 8 or step < 256 or end + 256 > used):
            raise ValueError("invalid process record offset")
        # SYSTEM_THREAD_INFORMATION occupies 80 bytes on x64.
        after_threads = offset + 256 + 80 * header.NumberOfThreads
        if after_threads > end:
            raise ValueError("truncated thread array")
        name = header.ImageName
        pid = header.UniqueProcessId or 0
        if name.Length % 2 or name.MaximumLength % 2 or name.Length > name.MaximumLength:
            raise ValueError("invalid process name length")
        if name.MaximumLength or name.Buffer:
            start = (name.Buffer or 0) - base
            if start % 2 or start < after_threads or start + name.MaximumLength > end:
                raise ValueError("process name outside its record")
        if name.Length:
            # Slicing copies bytes before the next native query reuses buffer.
            image = buffer[start:start + name.Length].decode("utf-16-le")
        else:
            image = {0: "System Idle", 4: "System"}.get(pid, f"pid {pid}")
        ft = header.CreateTime if header.CreateTime > 0 else None
        records.append(ProcessRecord(
            pid, image, filetime_to_unix(ft) if ft else None, ft,
            header.InheritedFromUniqueProcessId or 0, header.UserTime, header.KernelTime,
            header.WorkingSetPrivateSize if header.WorkingSetPrivateSize >= 0 else None,
            header.WorkingSetSize, header.PrivatePageCount, header.NumberOfThreads,
            header.HandleCount, header.PageFaultCount, header.HardFaultCount, header.ReadTransferCount,
            header.WriteTransferCount, header.OtherTransferCount, header.BasePriority,
            session_id=header.SessionId))
        if not step:
            return records
        offset = end


class MemoryCountersEx2(ct.Structure):
    _fields_ = [("cb", _U32), ("faults", _U32), ("peak_ws", _SIZE), ("ws", _SIZE),
                ("quota", _SIZE * 4), ("pagefile", _SIZE), ("peak_pagefile", _SIZE),
                ("private", _SIZE), ("private_ws", _SIZE), ("shared_commit", _U64)]


@lru_cache(maxsize=1)
def _kernel():
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.GetCurrentProcess.restype = _PTR
    kernel.OpenProcess.argtypes = [_U32, ct.c_int, _U32]
    kernel.OpenProcess.restype = _PTR
    kernel.CloseHandle.argtypes = [_PTR]
    kernel.GetProcessTimes.argtypes = [_PTR, _PTR, _PTR, _PTR, _PTR]
    kernel.GetProcessIoCounters.argtypes = [_PTR, _PTR]
    kernel.K32GetProcessMemoryInfo.argtypes = [_PTR, _PTR, _U32]
    kernel.K32EnumProcessModulesEx.argtypes = [_PTR, _PTR, _U32, _PTR, _U32]
    kernel.K32GetModuleBaseNameW.argtypes = [_PTR, _PTR, _PTR, _U32]
    return kernel


def _times(handle):
    created, exited, kernel, user = _U64(), _U64(), _U64(), _U64()
    if not _kernel().GetProcessTimes(handle, ct.byref(created), ct.byref(exited),
                                     ct.byref(kernel), ct.byref(user)):
        raise ct.WinError(ct.get_last_error())
    return created.value, exited.value, kernel.value, user.value


def _validate_native(records):
    """Check reserved fields against documented APIs on the first actual snapshot."""
    own = next((r for r in records if r.pid == os.getpid()), None)
    kernel = _kernel()
    handle = kernel.GetCurrentProcess()
    created, _, krn, user = _times(handle)
    if not own or own.filetime != created or not (0 <= own.kernel_ticks <= krn and 0 <= own.user_ticks <= user):
        raise ValueError("native process times failed validation")
    io = (_U64 * 6)()
    mem = MemoryCountersEx2()
    mem.cb = ct.sizeof(mem)
    if not kernel.GetProcessIoCounters(handle, io) or not kernel.K32GetProcessMemoryInfo(
            handle, ct.byref(mem), mem.cb):
        raise ct.WinError(ct.get_last_error())
    if not all(0 <= a <= b for a, b in zip((own.read_bytes, own.write_bytes, own.other_bytes), io[3:])):
        raise ValueError("native process I/O failed validation")
    # Allocating records and other workers can change the working set mid-check.
    for observed, reference in ((own.ws, mem.ws), (own.commit, mem.private), (own.mem, mem.private_ws)):
        if observed is None or not reference or abs(observed - reference) > max(8 * MiB, reference // 5):
            raise ValueError("native process memory failed validation")


class NativeProcesses:
    """One reusable allocation per sampler, including headroom for process churn."""

    def __init__(self, query=None, *, initial_size=2 * MiB, max_size=64 * MiB):
        validate_layout()
        if query is None:
            if sys.platform != "win32":
                raise OSError("native process accounting requires Windows")
            query = ct.WinDLL("ntdll").NtQuerySystemInformation
            query.restype = ct.c_int32
            query.argtypes = [_U32, _PTR, _U32, ct.POINTER(_U32)]
        self.query = query
        self.max_size = max_size
        self.buffer = ct.create_string_buffer(initial_size)
        self.validated = False

    def read(self):
        for _ in range(6):
            used = _U32()
            size = ct.sizeof(self.buffer)
            status = ct.c_int32(self.query(_PROCESS_INFO, self.buffer, size, ct.byref(used))).value
            if status == _LENGTH_MISMATCH:
                if used.value > self.max_size or size == self.max_size:
                    raise ValueError("native process buffer limit exceeded")
                capacity = min(self.max_size, max(size * 2, used.value + 128 * 1024))
                self.buffer = ct.create_string_buffer(capacity)
                continue
            if status != 0:
                raise OSError(f"NtQuerySystemInformation status 0x{status & 0xffffffff:08X}")
            records = parse_processes(self.buffer, used.value)
            if not self.validated:
                _validate_native(records)
                self.validated = True
            return records
        raise OSError("native process buffer did not stabilize")


def _optional(func):
    try:
        return func()
    except (psutil.AccessDenied, psutil.ZombieProcess, OSError, AttributeError, NotImplementedError, ValueError):
        return None


def psutil_processes():
    """Fallback uses only comparable counters. RSS is never a private working set."""
    records = []
    win = sys.platform == "win32"
    parents = _optional(lambda: psutil._pswindows.ppid_map()) if win else None
    for process in psutil.process_iter():
        if not process.pid:
            continue
        try:
            # process_iter may cache Process instances across PID reuse.
            if _optional(process.is_running) is False:
                continue
            with process.oneshot():
                pid = process.pid
                created = _optional(process.create_time)
                if created is not None and not (created > 0 and math.isfinite(created)):
                    created = None
                times = _optional(process.cpu_times)
                mem = _optional(process.memory_info)
                io = _optional(process.io_counters)
                record = ProcessRecord(
                    pid, _optional(process.name) or f"pid {pid}", created,
                    ppid=parents.get(pid) if parents is not None else _optional(process.ppid),
                    user_ticks=round(times.user * _TICKS) if times else None,
                    kernel_ticks=round(times.system * _TICKS) if times else None,
                    ws=getattr(mem, "rss", None), commit=getattr(mem, "private", None) if win else None,
                    threads=_optional(process.num_threads), handles=_optional(lambda: process.num_handles()),
                    faults=getattr(mem, "num_page_faults", None), read_bytes=getattr(io, "read_bytes", None),
                    write_bytes=getattr(io, "write_bytes", None), other_bytes=getattr(io, "other_bytes", None),
                    priority=_optional(process.nice) if win else None)
            records.append(record)
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    return records


def _delta(value, old):
    return value - old if value is not None and old is not None and value >= old >= 0 else None


def process_row(record, previous, elapsed, logical):
    """Use exact identities for all rates. A reset only invalidates its own counter."""
    cpu = core_cpu = kernel = read = write = io = hard = None
    if (previous and record.identity[1] and previous.identity == record.identity
            and elapsed > 0 and math.isfinite(elapsed)):
        user = _delta(record.user_ticks, previous.user_ticks)
        krn = _delta(record.kernel_ticks, previous.kernel_ticks)
        if krn is not None and logical:
            kernel = krn * 100 / (_TICKS * elapsed * logical)
        if krn is not None and user is not None:
            core_cpu = (user + krn) * 100 / (_TICKS * elapsed)
            if logical:
                cpu = core_cpu / logical
        r = _delta(record.read_bytes, previous.read_bytes)
        w = _delta(record.write_bytes, previous.write_bytes)
        h = _delta(record.hard_faults, previous.hard_faults)
        read = r / elapsed if r is not None else None
        write = w / elapsed if w is not None else None
        hard = h / elapsed if h is not None else None
        if read is not None and write is not None:
            io = read + write
    return dict(pid=record.pid, created=record.created, filetime=record.filetime, name=record.name,
                ppid=record.ppid, cpu=cpu, core_cpu=core_cpu, kernel=kernel,
                mem=record.mem, ws=record.ws, commit=record.commit, threads=record.threads,
                handles=record.handles, faults=record.faults, hard=hard, hard_faults=record.hard_faults,
                io=io, read=read, write=write, read_bytes=record.read_bytes, write_bytes=record.write_bytes,
                other_bytes=record.other_bytes, priority=record.priority, base_priority=record.base_priority,
                eco=None, session_id=record.session_id)


def _matches(handle, created, filetime):
    actual, exited, _, _ = _times(handle)
    return not exited and matches_filetime(actual, filetime or created)


def process_modules(pid, created, filetime=None):
    """Read module basenames on demand, never walking an address-space map."""
    if sys.platform != "win32" or pid in (0, 4) or not (filetime or created):
        return ()
    try:
        kernel = _kernel()
        handle = kernel.OpenProcess(0x0400 | 0x0010, False, pid)  # query information + read VM
        if not handle:
            return ()
        try:
            if not _matches(handle, created, filetime):
                return ()
            count = 256
            needed = _U32()
            for _ in range(4):
                handles = (_PTR * count)()
                if not kernel.K32EnumProcessModulesEx(handle, handles, ct.sizeof(handles),
                                                       ct.byref(needed), 3):  # LIST_MODULES_ALL
                    return ()
                count = needed.value // ct.sizeof(_PTR)
                if needed.value % ct.sizeof(_PTR) or count > 4096:
                    return ()
                if count <= len(handles):
                    break
                count += 16
            else:
                return ()
            buf = ct.create_unicode_buffer(512)
            names = []
            for module in handles[:count]:
                n = kernel.K32GetModuleBaseNameW(handle, module, buf, len(buf))
                if 0 < n < len(buf) and buf.value.lower().endswith((".dll", ".pyd", ".node")):
                    names.append(buf.value)
            return tuple(names) if _matches(handle, created, filetime) else ()
        finally:
            kernel.CloseHandle(handle)
    except (OSError, AttributeError):
        return ()


def _metadata(pid, created, filetime):
    """Pin native identity across psutil's separate lookups and recheck on exit."""
    handle = None
    try:
        if sys.platform == "win32":
            handle = _kernel().OpenProcess(0x1000, False, pid)  # limited query
            if not handle or not _matches(handle, created, filetime):
                return {"denied": True}
        process = psutil.Process(pid)
        if not handle and process.create_time() != created:
            return {"denied": True}
        with process.oneshot():
            exe = _optional(process.exe)
            command = _optional(process.cmdline)
            cwd = _optional(process.cwd)
        if handle:
            from gpuwatch_actions import process_policy
            priority, eco = process_policy(pid, filetime or created)
            if not _matches(handle, created, filetime):
                return {"denied": True}
        else:
            priority = eco = None
            if psutil.Process(pid).create_time() != created:
                return {"denied": True}
        return dict(exe=exe, cmdline=tuple(command) if command is not None else None,
                    cwd=cwd, denied=command is None, priority=priority, eco=eco)
    except (OSError, psutil.Error, ValueError, AttributeError):
        return {"denied": True}
    finally:
        if handle:
            _kernel().CloseHandle(handle)


def _identity(row):
    return row["pid"], row["filetime"] or row["created"]


def _parent_name(row, by_pid):
    parent = by_pid.get(row["ppid"])
    if (parent and parent["created"] and row["created"]
            and _identity(parent)[1] <= _identity(row)[1]):
        return parent["name"]
    return None


def _entry(row, parent, metadata, services, labels):
    entry = dict(pid=row["pid"], name=row["name"], created=row["created"], filetime=row["filetime"],
                 parent=parent, ppid=row["ppid"], cmdline=None, exe=None, cwd=None, services=services,
                 pending=metadata is None, denied=False)
    if metadata:
        entry.update(metadata)
    entry["stack"] = tuple(dict.fromkeys((*runtime_labels(row["name"], services=services), *labels)))
    # Most command parsing and redaction occurs off the sampler thread. If
    # the parent has since exited, refresh its description from the live set.
    summaries = entry.pop("_summaries", None)
    if summaries and summaries[0] == (row["name"], parent, row["ppid"]):
        suffix = redact_summary("Services: " + ", ".join(services)) if services else ""
        entry["description"] = "   ".join(filter(None, (summaries[1], suffix)))
        entry["detail_description"] = "   ".join(filter(None, (summaries[2], suffix)))
    else:
        entry["description"] = describe(entry)
    return entry


class CpuProcCache:
    """Single bounded metadata worker with a fresh priority queue on each sample.

    Only the sampler updates the active set and builds row dictionaries. Worker
    results are replaced as a unit, never mutated after publication.
    """
    MAX_PENDING = 128
    MAX_DEEP = 4
    REFRESH = 30

    def __init__(self):
        self._condition = threading.Condition()
        self._stop = threading.Event()
        self._queue = deque()
        self._active = set()
        self._busy = None
        self._metadata = {}
        self._labels = {}
        self._services = {}
        self._next_service = 0
        self._entries = {}
        self._worker = threading.Thread(target=self._run, name="cpu-process-enrichment", daemon=True)
        self._worker.start()

    def close(self, timeout=2.0):
        self._stop.set()
        self.suspend()
        if self._worker is not threading.current_thread():
            self._worker.join(timeout)
        with self._condition:
            self._metadata.clear()
            self._services.clear()
            self._labels.clear()
            self._entries.clear()

    def suspend(self):
        with self._condition:
            self._active.clear()
            self._queue.clear()
            self._condition.notify()

    def populate(self, rows):
        now = time.monotonic()
        by_pid = {row["pid"]: row for row in rows}
        own_session = by_pid.get(os.getpid(), {}).get("session_id")
        active = {_identity(r) for r in rows if r["created"]}
        high = [r for r in rows if r["created"] and r["pid"] > 4 and
                ((r["cpu"] or 0) >= 1 or (r["io"] or 0) >= MiB or (r["mem"] or 0) >= 256 * MiB)]
        high.sort(key=lambda r: (r["cpu"] or 0, r["io"] or 0, r["mem"] or 0), reverse=True)
        hot = {_identity(r) for r in high[:self.MAX_DEEP]}
        with self._condition:
            self._active = active
            for cache in (self._metadata, self._labels, self._services):
                for key in cache.keys() - active:
                    del cache[key]
            metadata = self._metadata.copy()
            labels = self._labels.copy()
            services = self._services.copy()
            self._queue.clear()
            need_services = sys.platform == "win32" and now >= self._next_service and self._busy != "services"
            # Put costly processes first, new entries before refreshes. Avoid
            # scanning a different set of hundreds of DLL lists every minute.
            due = []
            for row in rows:
                key = _identity(row)
                if key not in active or key == self._busy:
                    continue
                basic = key not in metadata or now >= metadata[key][0]
                deep = key in hot and (key not in labels or now >= labels[key][0])
                if basic or deep:
                    rank = (key not in hot, key in metadata, row.get("session_id") != own_session,
                            -(row["mem"] or row["ws"] or 0))
                    due.append((rank, key, row, deep))
            due.sort(key=lambda job: job[0])
            for _, key, row, deep in due[:self.MAX_PENDING - int(need_services)]:
                context = (row["created"], row["name"], _parent_name(row, by_pid), row["ppid"])
                self._queue.append((key, context, deep))
            if need_services:
                self._queue.insert(min(8, len(self._queue)), ("services", None, None))
            if self._queue:
                self._condition.notify()

        entries = {}
        for row in rows:
            key = _identity(row)
            parent_name = _parent_name(row, by_pid)
            data = metadata[key][1] if key in metadata else None
            modules = labels[key][1] if key in labels else ()
            names = services.get(key, ())
            # Keep active commands in memory only. Cache the sanitized summary
            # separately from each detached snapshot.
            stamp = (row["name"], parent_name, row["ppid"], data, names, modules)
            cached = self._entries.get(key)
            if not cached or cached[0] != stamp:
                cached = stamp, _entry(row, parent_name, data, names, modules)
            entries[key] = cached
            row["e"] = cached[1].copy()
            if data:
                if data.get("priority") is not None:
                    row["priority"] = data["priority"]
                row["eco"] = data.get("eco")
        self._entries = entries

    def _refresh_services(self, captured):
        from cpuwatch_win32 import service_pid_map
        try:
            service_map = service_pid_map()
        except (OSError, AttributeError, ValueError):
            service_map = {}
        with self._condition:
            self._services = {k: tuple(service_map[k[0]]) for k in captured & self._active
                              if k[0] in service_map}
            self._next_service = time.monotonic() + self.REFRESH

    def _enrich(self, key, context, deep):
        pid, identity = key
        created, name, parent, ppid = context
        filetime = identity if isinstance(identity, int) else None
        data = _metadata(pid, created, filetime)
        entry = dict(data, name=name, parent=parent, ppid=ppid)
        data["_summaries"] = (name, parent, ppid), describe(entry), describe(entry, detail=True)
        labels = ()
        if deep and not self._stop.is_set():
            labels = runtime_labels("", process_modules(pid, created, filetime))
        with self._condition:
            if key in self._active and not self._stop.is_set():
                self._metadata[key] = time.monotonic() + self.REFRESH, data
                if deep:
                    self._labels[key] = time.monotonic() + 60, labels

    def _run(self):
        batch = 0
        while not self._stop.is_set():
            with self._condition:
                self._condition.wait_for(lambda: self._queue or self._stop.is_set())
                if self._stop.is_set():
                    return
                key, context, deep = self._queue.popleft()
                self._busy = key
                if key == "services":
                    captured = self._active.copy()
            try:
                if key == "services":
                    self._refresh_services(captured)
                else:
                    self._enrich(key, context, deep)
            except Exception:
                # Metadata is optional. Never put a process argument or exception
                # containing one on stderr, in diagnostics, or in a log.
                pass
            finally:
                with self._condition:
                    self._busy = None
            # Windows rounds short waits up to a full timer tick on some hosts.
            # Pace small batches to populate the first frame during priming.
            batch += 1
            if batch >= 8:
                batch = 0
                self._stop.wait(0.003)


class ProcessSampler:
    """Own the counter source, exact baselines and enrichment lifetime per session."""

    def __init__(self, logical_processors):
        self.logical = logical_processors
        self.source = "NtQuerySystemInformation"
        self.diagnostic = ""
        self.cache = CpuProcCache()
        self.previous = {}
        self.timestamp = None
        try:
            self.native = NativeProcesses()
        except (AttributeError, OSError, ValueError, MemoryError) as exc:
            self._fallback(exc)

    def _fallback(self, exc):
        self.source = "psutil"
        self.diagnostic = f"Native process snapshot unavailable ({exc})"
        self.native = None
        self.reset()

    def reset(self):
        self.previous = {}
        self.timestamp = None
        self.cache.suspend()

    def close(self):
        self.cache.close()

    def prime(self):
        self.reset()
        self.sample()

    def sample(self):
        if self.native is not None:
            try:
                records = self.native.read()
            except (AttributeError, OSError, ValueError, MemoryError) as exc:
                self._fallback(exc)
        if self.native is None:
            records = psutil_processes()
        now = time.perf_counter_ns()
        elapsed = (now - self.timestamp) / 1e9 if self.timestamp is not None else 0
        rows = [process_row(record, self.previous.get(record.identity), elapsed, self.logical)
                for record in records if record.pid]
        self.previous = {r.identity: r for r in records if r.pid and r.created}
        self.timestamp = now
        self.cache.populate(rows)
        return rows
