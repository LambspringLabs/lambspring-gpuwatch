"""CPU sampling sessions and detached views shared by Tk and terminal clients."""

from dataclasses import dataclass
import time
from typing import TypedDict

from cpuwatch_processes import ProcessSampler
from cpuwatch_win32 import SystemCollector
from gpuwatch_shared import describe


SORTS = ("cpu", "ram", "io", "threads", "handles", "name", "pid")


def process_key(row):
    """Native rows carry exact FILETIME. GPU and portable rows carry Unix seconds."""
    return row["pid"], row.get("filetime") or row["e"].get("created")


def matches(row, query, ai=None):
    """Filter only detached metadata. Never query a PID from the render thread."""
    e = row["e"]
    needle = query.strip().casefold()
    if not needle:
        return True
    fields = (str(row["pid"]), e.get("name"), e.get("exe"), " ".join(e.get("cmdline") or ()),
              " ".join(e.get("stack") or ()), " ".join(e.get("services") or ()),
              e.get("description") or describe(e, ai))
    return any(needle in field.casefold() for field in fields if field)


def sorted_rows(rows, sort):
    if sort == "pid":
        return sorted(rows, key=lambda row: row["pid"])
    if sort == "name":
        return sorted(rows, key=lambda r: (not r.get("name"), (r.get("name") or "").casefold(), r["pid"]))
    field = "mem" if sort == "ram" else sort
    return sorted(rows, key=lambda r: (r.get(field) is None, -(r.get(field) or 0), r["pid"]))


class CpuSnapshot(TypedDict):
    system: dict
    rows: list[dict]
    source: str
    diagnostic: str
    sample_ms: float
    timestamp: float
    tick_n: int


@dataclass
class CpuState:
    snapshot: CpuSnapshot
    sort: str = "cpu"
    show_all: bool = True
    detail: bool = False
    raw: bool = False
    interval: float = 1.0
    paused: bool = False
    query: str = ""

    def __post_init__(self):
        self.system = self.snapshot["system"]
        rows = self.snapshot["rows"]
        self.total = len(rows)
        self.incomplete = sum(r["e"].get("cmdline") is None for r in rows)
        if self.query:
            rows = [r for r in rows if matches(r, self.query)]
        self.matched = len(rows)
        if not self.show_all:
            # A missing delta (new process) isn't evidence of idleness.
            rows = [r for r in rows if r.get("cpu") != 0 or r.get("io") != 0]
        self.rows = sorted_rows(rows, self.sort)


class CpuSession:
    """Own all CPU baselines on a single sampling thread."""

    def __init__(self):
        self.system = SystemCollector()
        self.processes = None
        self.tick_n = 0

    def open(self):
        self.system.open()
        self.processes = ProcessSampler(self.system.logical)
        return self

    def prime(self):
        self.system.prime()
        self.processes.prime()

    def tick(self, raw=False):
        start = time.perf_counter_ns()
        system = self.system.sample(raw=raw)
        rows = self.processes.sample()
        self.tick_n += 1
        return CpuSnapshot(system=system, rows=rows, source=self.processes.source,
                           diagnostic=self.processes.diagnostic, timestamp=time.time(),
                           sample_ms=(time.perf_counter_ns() - start) / 1e6, tick_n=self.tick_n)

    def close(self):
        try:
            if self.processes is not None:
                self.processes.close()
                self.processes = None
        finally:
            self.system.close()


def check_device(nv, index):
    count = nv.nvmlDeviceGetCount()
    if not count:
        raise RuntimeError("No NVIDIA GPU was detected")
    if not 0 <= index < count:
        raise ValueError(f"GPU index {index} is out of range for {count} NVIDIA device(s)")


def gpu_summary(nv, handle):
    """Four read-only sensors. Match GPUWatch's memory version and fallback."""
    def read(fn):
        try:
            return fn()
        except Exception:
            return None

    memory = read(lambda: nv.nvmlDeviceGetMemoryInfo(handle, nv.nvmlMemory_v2))
    if memory is None:
        memory = read(lambda: nv.nvmlDeviceGetMemoryInfo(handle))
    return dict(util=read(lambda: nv.nvmlDeviceGetUtilizationRates(handle).gpu),
                used=getattr(memory, "used", None), total=getattr(memory, "total", None),
                temp=read(lambda: nv.nvmlDeviceGetTemperature(handle, nv.NVML_TEMPERATURE_GPU)),
                power=read(lambda: nv.nvmlDeviceGetPowerUsage(handle) / 1000))
