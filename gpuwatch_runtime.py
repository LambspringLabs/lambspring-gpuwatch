"""Background sampling and verified process actions for the desktop dashboard."""

import ctypes
import math
import os
import queue
import threading
import time
from contextlib import nullcontext
from dataclasses import dataclass

from types import SimpleNamespace
import psutil

from cpuwatch import CpuSession, check_device, gpu_summary, matches
import gpuwatch_actions as actions
from gpuwatch_actions import (ApplicationPlan, ProcessActionError, ProcessTarget,
                              PROTECTED_NAMES, _is_critical_process)
from gpuwatch_history import FlightRecorder, default_record_path


# The original runtime API also accepts injected psutil process providers.
# Windows processes use the same verified handle as the new GUI actions.
_Process = psutil.Process


def _terminate(process, created):
    if isinstance(process, _Process):
        return actions._terminate_verified(process, created)
    return process.terminate()


def end_process(pid, created):
    return actions.end_process(pid, created, _critical=_is_critical_process, _terminate=_terminate)


def capture_application(pid, created):
    return actions.capture_application(pid, created, _critical=_is_critical_process)


def end_application(plan):
    return actions.end_application(plan, _critical=_is_critical_process, _terminate=_terminate)


ENTRY_FIELDS = ("pid", "name", "exe", "cmdline", "denied", "created", "ppid", "parent",
                "user", "cwd", "stack", "cpu", "rss", "threads", "gone")


def _plain(value):
    """Detach nested containers and convert native sensor values to displayable data."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, dict):
        return {key: _plain(item) for key, item in list(value.items())}
    if isinstance(value, (list, tuple, set)):
        return [_plain(item) for item in value]
    if isinstance(value, (ctypes.Structure, ctypes.Union)):
        return {field[0]: _plain(getattr(value, field[0])) for field in value._fields_}
    if isinstance(value, ctypes.Array):
        return _plain(value[:])
    scalar = getattr(value, "value", value)
    if scalar is not value:
        return _plain(scalar)
    return str(value)


def _safe(function, *args):
    try:
        return function(*args)
    except Exception:
        return None


def snapshot_state(state, backend):
    """Return an independent packet: consumers never see mutable cache or native objects."""
    cache_lock = getattr(state.pcache, "lock", None)
    with cache_lock if cache_lock is not None else nullcontext():
        rows = []
        for source in state.rows:
            row = {key: _plain(value) for key, value in source.items() if key != "e"}
            entry = source.get("e") or {}
            row["e"] = {key: _plain(entry.get(key)) for key in ENTRY_FIELDS}
            rows.append(row)
    system_api = getattr(backend, "psutil", psutil)
    memory = _safe(system_api.virtual_memory)
    ai = state.ai
    return {
        "static": _plain(state.gpu.static),
        "sample": _plain(state.sample),
        "rows": rows,
        "adapters": _plain(getattr(state, "adapters", [])),
        "adapter_mem": _plain(state.adapter_mem),
        "luid_names": _plain(state.luid_names),
        "nv_luid": state.nv_luid,
        "ded_sum": state.ded_sum,
        "sh_sum": state.sh_sum,
        "bogus": state.bogus,
        "bogus_ded": state.bogus_ded,
        "sample_ms": state.sample_ms,
        "tick_n": state.tick_n,
        "attribution_error": getattr(state, "attribution_error", None),
        "pdh_errors": _plain(getattr(state.pdh, "err", {})),
        "ai": {"ollama": _plain(ai.ollama), "lms": _plain(ai.lms),
               "ollama_version": ai.ollama_version, "ollama_err": ai.ollama_err,
               "lms_err": ai.lms_err},
        "system": {"ram_used": getattr(memory, "used", None),
                   "ram_total": getattr(memory, "total", None),
                   "ram_percent": getattr(memory, "percent", None),
                   "cpu_percent": _safe(system_api.cpu_percent)},
        "timestamp": time.time(),
    }


def _interval(value):
    value = float(value)
    if not math.isfinite(value) or value <= 0:
        raise ValueError("Refresh interval must be a finite positive number.")
    return value


class _Worker(threading.Thread):
    """Own a monitoring session; publish only its latest detached snapshot."""

    def __init__(self, backend, gpu_index=0, interval=1.0):
        super().__init__(name="gpuwatch-monitor", daemon=True)
        self.backend = backend
        self.gpu_index = gpu_index
        self.snapshots = queue.Queue(maxsize=1)
        self._interval = _interval(interval)
        self._paused = False
        self._control_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake = threading.Event()

    def set_paused(self, paused):
        with self._control_lock:
            self._paused = bool(paused)
        self._wake.set()

    def set_interval(self, interval):
        interval = _interval(interval)
        with self._control_lock:
            self._interval = interval
        self._wake.set()

    def close(self):
        """Request shutdown without blocking the GUI; run() closes session resources."""
        self._stop_event.set()
        self._wake.set()

    def _publish(self, packet):
        try:
            self.snapshots.put_nowait(packet)
        except queue.Full:
            try:
                self.snapshots.get_nowait()
            except queue.Empty:
                pass
            self.snapshots.put_nowait(packet)

    def _wait_for_next(self, start, interval):
        period = max(1, int(interval * 1e9))
        now = time.perf_counter_ns()
        deadline = start + period
        if deadline < now:
            deadline += ((now - deadline) // period + 1) * period
        if self._wake.wait((deadline - now) / 1e9):
            return time.perf_counter_ns()
        return deadline


def _init_nvml(nv):
    if nv is None:
        raise RuntimeError("Python NVIDIA binding unavailable (install nvidia-ml-py)")
    nv.nvmlInit()


class DashboardWorker(_Worker):
    """Original GPU worker. Driver failures still produce a fatal packet."""

    def run(self):
        backend = self.backend
        pdh = pcache = ai = None
        initialized = False
        phase = "NVIDIA monitoring"
        try:
            _init_nvml(backend.nv)
            initialized = True
            phase = f"NVIDIA GPU {self.gpu_index}"
            check_device(backend.nv, self.gpu_index)
            gpu = backend.Gpu(self.gpu_index)
            phase = "Windows GPU performance counters"
            pdh = backend.Pdh()
            if self._stop_event.is_set():
                return
            pcache = backend.ProcCache()
            ai = backend.AiServers()
            state = backend.State(gpu, pdh, pcache, ai)
            system_api = getattr(backend, "psutil", psutil)
            _safe(system_api.cpu_percent)  # baseline for the first system CPU sample
            pdh.collect()
            if self._stop_event.wait(0.4):
                return
            phase = "GPU sampling"
            last_packet = None
            deadline = time.perf_counter_ns()
            re_prime = False
            while not self._stop_event.is_set():
                self._wake.clear()
                with self._control_lock:
                    paused, interval = self._paused, self._interval
                if paused:
                    re_prime = True
                    if last_packet is not None and (not last_packet["paused"] or last_packet["interval"] != interval):
                        last_packet = _plain(last_packet)
                        last_packet.update(paused=True, interval=interval)
                        self._publish(_plain(last_packet))
                    self._wake.wait(0.5)
                    continue
                if re_prime or time.perf_counter_ns() - deadline > max(5, interval * 3) * 1e9:
                    pdh.collect()
                    _safe(system_api.cpu_percent)
                    if self._stop_event.wait(0.4):
                        break
                    deadline = time.perf_counter_ns()
                    re_prime = False
                state.interval = interval
                state.tick()
                if self._stop_event.is_set():
                    break
                packet = snapshot_state(state, backend)
                packet.update(paused=False, interval=interval)
                last_packet = _plain(packet)
                self._publish(packet)
                deadline = self._wait_for_next(deadline, interval)
        except Exception as exc:
            if not self._stop_event.is_set():
                hint = ("Check that an NVIDIA GPU and its driver are installed, and that the selected GPU index exists."
                        if phase.startswith("NVIDIA") else "Close and reopen GPUWatch. Check the Windows GPU driver if this persists.")
                self._publish({"error": f"Could not start {phase}: {exc}. {hint}",
                               "fatal": True, "timestamp": time.time()})
        finally:
            for resource in (pcache, ai, pdh):
                if resource is not None:
                    _safe(resource.close)
            if initialized:
                _safe(backend.nv.nvmlShutdown)



class _CpuWorker(_Worker):
    raw = False

    def run(self):
        self.name = "cpuwatch-monitor"
        session = CpuSession()
        try:
            session.open()
            deadline = None
            while not self._stop_event.is_set():
                self._wake.clear()
                with self._control_lock:
                    interval = self._interval
                if deadline is None or time.perf_counter_ns() - deadline > max(5, interval * 3) * 1e9:
                    session.prime()
                    if self._stop_event.wait(0.35):
                        break
                    deadline = time.perf_counter_ns()
                packet = session.tick(raw=self.raw)
                if self._stop_event.is_set():
                    break
                self._publish(packet)
                deadline = self._wait_for_next(deadline, interval)
        except Exception as exc:
            self._publish(dict(error=f"CPU sampling failed: {exc}", fatal=True, timestamp=time.time()))
        finally:
            session.close()


class _SummaryWorker(_Worker):
    """Driver latency cannot block CPU startup, sampling or UI navigation."""

    def run(self):
        self.name = "gpuwatch-summary"
        nv = self.backend.nv
        initialized = False
        try:
            _init_nvml(nv)
            initialized = True
            check_device(nv, self.gpu_index)
            handle = nv.nvmlDeviceGetHandleByIndex(self.gpu_index)
            while not self._stop_event.is_set():
                summary = gpu_summary(nv, handle)
                if not any(v is not None for v in summary.values()):
                    raise RuntimeError("NVIDIA device stopped responding")
                self._publish(dict(gpu=summary, timestamp=time.time()))
                self._stop_event.wait(2.5)
        except Exception as exc:
            self._publish(dict(error=str(exc), fatal=True, timestamp=time.time()))
        finally:
            if initialized:
                _safe(nv.nvmlShutdown)


@dataclass
class View:
    sort: str
    show_all: bool = True
    detail: bool = False
    raw: bool = False
    query: str = ""
    selected: tuple | None = None
    scroll: tuple = (0.0, 0.0)


def make_state(packet, sort, show_all, detail, interval, paused, query=""):
    """Adapt detached GPU data to both original renderers."""
    key = {
        "vram": lambda r: (r["bogus"], -(r["local"] or 0), -(r["ded"] or 0), -(r["gpu"] or 0)),
        "gpu": lambda r: (-(r["gpu"] or 0), -(r["local"] or 0)),
        "shared": lambda r: (-(r["sh"] or 0), -(r["local"] or 0)),
        "cpu": lambda r: (-(r["e"].get("cpu") or 0), -(r["local"] or 0)),
        "name": lambda r: ((r["e"].get("name") or "").lower(), r["pid"]),
        "pid": lambda r: r["pid"],
    }[sort]
    data = dict(packet)
    rows = data["rows"]
    ai = SimpleNamespace(**packet["ai"])
    if query:
        rows = [r for r in rows if matches(r, query, ai)]
    data.update(gpu=SimpleNamespace(static=packet["static"]), adapters=packet.get("adapters", []),
                rows=sorted(rows, key=key), ai=ai, pdh=SimpleNamespace(err=packet["pdh_errors"]),
                system_snapshot=packet["system"], sort=sort, show_all=show_all, detail=detail,
                interval=interval, paused=paused, query=query, total=len(packet["rows"]))
    return SimpleNamespace(**data)


class DashboardCoordinator:
    """The UI thread owns tab state. Each activation gets a fresh latest-only queue.

    Removing a worker from the registry revokes that generation's publication
    rights immediately, even if an OS query returns after cancellation.
    """

    def __init__(self, backend, gpu_index=0, interval=1.0, tab="auto", *, fallback=False,
                 recorder=None, record_path=None, high_res_seconds=1800, rollup_seconds=21600,
                 replay_path=None):
        self.backend = backend
        self.gpu_index = gpu_index
        self.interval = _interval(interval)
        self.paused = self.closed = self.raw = False
        self.active = "cpu" if tab == "cpu" else "gpu"
        self._fallback = tab == "auto" or (tab == "gpu" and fallback)
        self._workers = {}
        self._retired = []
        self._frames = {}
        self._ticks = {"cpu": 0, "gpu": 0}
        self.errors = {}
        self.summary = None
        self.replay_only = bool(replay_path)
        self._owns_recorder = recorder is None
        if self.replay_only:
            self.recorder = recorder if recorder is not None else FlightRecorder.open_readonly(replay_path)
        else:
            self.recorder = (recorder if recorder is not None
                             else FlightRecorder(db_path=record_path,
                                                 high_res_seconds=high_res_seconds,
                                                 rollup_seconds=rollup_seconds))
        self._activate()

    def _start(self, name, factory):
        worker = factory(self.backend, self.gpu_index, self.interval)
        if name == "cpu":
            worker.raw = self.raw
        self._workers[name] = worker
        worker.start()

    def _retire(self, name):
        worker = self._workers.pop(name, None)
        if worker:
            worker.close()
            self._retired.append(worker)

    def _activate(self):
        if self.paused or self.closed or self.replay_only:
            return
        if self.active == "cpu":
            if "cpu" not in self.errors and "cpu" not in self._workers:
                self._start("cpu", _CpuWorker)
            if "gpu" not in self.errors and "summary" not in self._workers:
                self._start("summary", _SummaryWorker)
        elif "gpu" not in self.errors and "gpu" not in self._workers:
            self._start("gpu", DashboardWorker)

    def select_tab(self, tab):
        if tab not in self._ticks:
            raise ValueError("Unknown monitoring tab")
        self._fallback = False
        if tab == self.active:
            return
        for name in tuple(self._workers):
            self._retire(name)
        self.summary = None
        self.active = tab
        self._activate()

    def retry(self, tab=None):
        tab = tab or self.active
        if tab not in self.errors:
            return
        del self.errors[tab]
        self._frames.pop(tab, None)
        self._activate()

    def set_raw(self, raw):
        self.raw = raw
        if "cpu" in self._workers:
            self._workers["cpu"].raw = raw

    def set_paused(self, paused):
        if self.paused == paused:
            return
        self.paused = paused
        # Also suspend the independent GPU enrichment and local AI threads.
        if paused:
            for name in tuple(self._workers):
                self._retire(name)
            self.summary = None
        else:
            self._activate()

    def set_interval(self, seconds):
        self.interval = _interval(seconds)
        for worker in self._workers.values():
            worker.set_interval(self.interval)

    def latest(self, tab=None):
        return self._frames.get(tab or self.active)

    def history_stats(self):
        if self.recorder is None:
            return {}
        try:
            return self.recorder.stats()
        except Exception:
            return {}

    def poll(self):
        """Return only a newly published active frame, or None while waiting."""
        self._retired = [w for w in self._retired if w.is_alive()]
        for name in ("summary", self.active):
            worker = self._workers.get(name)
            if not worker:
                continue
            try:
                packet = worker.snapshots.get_nowait()
            except queue.Empty:
                continue
            if packet.get("fatal"):
                self._retire(name)
                tab = "gpu" if name == "summary" else name
                self.errors[tab] = packet["error"]
                self._frames.pop(tab, None)
                if name == "summary":
                    self.summary = None
                    continue
                if self._fallback and name == "gpu":
                    self.select_tab("cpu")
                    return None
                return packet
            if name == "summary":
                self.summary = packet
                continue
            self._fallback = False
            if name == "cpu":
                if self.summary and time.time() - self.summary["timestamp"] < 6:
                    packet["gpu"] = self.summary["gpu"]
                packet["gpu_error"] = self.errors.get("gpu")
            self._ticks[name] += 1
            packet.setdefault("interval", self.interval)
            packet.update(tab=name, tick_n=self._ticks[name])
            self._frames[name] = packet
            if self.recorder is not None and not self.replay_only:
                try:
                    self.recorder.record(packet)
                except Exception:
                    pass
            return packet
        return None

    def close(self, wait=True):
        self.closed = True
        for name in tuple(self._workers):
            self._retire(name)
        if wait:
            deadline = time.monotonic() + 3
            for worker in self._retired:
                worker.join(max(0, deadline - time.monotonic()))
            if self.recorder is not None and self._owns_recorder:
                _safe(self.recorder.close)
