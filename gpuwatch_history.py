"""Tiered SQLite Flight Recorder for GPUWatch and CPUWatch telemetry.

Stdlib-only, thread-safe, zero-bloat history recorder supporting:
- In-memory circular recording (zero disk I/O)
- WAL-backed persistent recording with hard size ceiling
- Read-only clip inspection and atomic full/windowed clip export
- Keyframe + delta process compression with lossless per-second reconstruction
- Automatic low-noise spike scoring and two-tier (1s -> 10s) rollup compaction
"""

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import socket
import sqlite3
import tempfile
import threading
import time


SCHEMA_VERSION = "flight-recorder/1"

DEFAULT_HIGH_RES_SECONDS = 1800
DEFAULT_ROLLUP_SECONDS = 21600
DEFAULT_ROLLUP_BUCKET_SECONDS = 10
DEFAULT_MAX_DB_BYTES = 24 * 1024 * 1024
KEYFRAME_INTERVAL = 30

MAX_KEYFRAME_PROCS = 80
MAX_ROLLUP_PROCS = 25
MAINTENANCE_INTERVAL = 30

STATE_SPAWNED = 1
STATE_EXITED = 2

_MIB = 1024 * 1024
_MAX_CMDLINE_LEN = 2048

_SENSOR_KEYS = (
    "sample_ms",
    "cpu_util",
    "cpu_busy",
    "cpu_user",
    "cpu_kernel",
    "cpu_dpc",
    "cpu_isr",
    "cpu_mhz",
    "ready_q",
    "ctx_s",
    "calls_s",
    "irq_s",
    "dpc_s",
    "proc_count",
    "thread_count",
    "handle_count",
    "ram_used",
    "ram_total",
    "ram_standby",
    "ram_modified",
    "ram_free",
    "commit_used",
    "commit_limit",
    "np_pool",
    "p_pool",
    "page_reads_s",
    "disk_read_bps",
    "disk_write_bps",
    "disk_lat_ms",
    "disk_queue",
    "busiest_disk",
    "busiest_pct",
    "net_rx_bps",
    "net_tx_bps",
    "gpu_util",
    "gpu_mem_used",
    "gpu_mem_total",
    "gpu_temp",
    "gpu_power",
    "gpu_copy_max",
    "gpu_3d_max",
    "gpu_compute_max",
    "gpu_shared_sum",
    "gpu_local_sum",
)

_PROC_SAMPLE_COLS = (
    "cpu",
    "kernel",
    "mem",
    "ws",
    "commit_bytes",
    "threads",
    "handles",
    "io_bps",
    "read_bps",
    "write_bps",
    "hard_faults",
    "vram_local",
    "vram_ded",
    "vram_shared",
    "gpu_pct",
    "gpu_3d",
    "gpu_compute",
    "gpu_copy",
    "gpu_sm",
)

_SPIKE_TAG_ORDER = ("CPU", "READYQ", "DISK", "FAULTS", "RAM", "VRAM", "GPU")

_REQUIRED_TABLES = frozenset({
    "meta",
    "proc_meta",
    "frames",
    "proc_samples",
    "rollups",
    "rollup_procs",
})

_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS proc_meta (
    proc_id INTEGER PRIMARY KEY AUTOINCREMENT,
    pid INTEGER NOT NULL,
    created_key REAL NOT NULL,
    created REAL,
    name TEXT NOT NULL,
    exe TEXT,
    cmdline TEXT,
    stack TEXT,
    description TEXT,
    first_ts REAL NOT NULL,
    last_ts REAL NOT NULL,
    UNIQUE(pid, created_key)
);

CREATE TABLE IF NOT EXISTS frames (
    frame_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    mono_ns INTEGER NOT NULL,
    tab TEXT NOT NULL,
    is_keyframe INTEGER NOT NULL DEFAULT 0,
    sample_ms REAL,
    cpu_util REAL,
    cpu_busy REAL,
    cpu_user REAL,
    cpu_kernel REAL,
    cpu_dpc REAL,
    cpu_isr REAL,
    cpu_mhz REAL,
    ready_q REAL,
    ctx_s REAL,
    calls_s REAL,
    irq_s REAL,
    dpc_s REAL,
    proc_count INTEGER,
    thread_count INTEGER,
    handle_count INTEGER,
    ram_used INTEGER,
    ram_total INTEGER,
    ram_standby INTEGER,
    ram_modified INTEGER,
    ram_free INTEGER,
    commit_used INTEGER,
    commit_limit INTEGER,
    np_pool INTEGER,
    p_pool INTEGER,
    page_reads_s REAL,
    disk_read_bps REAL,
    disk_write_bps REAL,
    disk_lat_ms REAL,
    disk_queue REAL,
    busiest_disk TEXT,
    busiest_pct REAL,
    net_rx_bps REAL,
    net_tx_bps REAL,
    gpu_util REAL,
    gpu_mem_used INTEGER,
    gpu_mem_total INTEGER,
    gpu_temp REAL,
    gpu_power REAL,
    gpu_copy_max REAL,
    gpu_3d_max REAL,
    gpu_compute_max REAL,
    gpu_shared_sum INTEGER,
    gpu_local_sum INTEGER,
    gap_before REAL,
    lps_json TEXT,
    spike_score REAL NOT NULL DEFAULT 0.0,
    spike_tags TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_frames_ts ON frames(ts);
CREATE INDEX IF NOT EXISTS idx_frames_tab_ts ON frames(tab, ts);

CREATE TABLE IF NOT EXISTS proc_samples (
    frame_id INTEGER NOT NULL,
    proc_id INTEGER NOT NULL,
    cpu REAL,
    kernel REAL,
    mem INTEGER,
    ws INTEGER,
    commit_bytes INTEGER,
    threads INTEGER,
    handles INTEGER,
    io_bps REAL,
    read_bps REAL,
    write_bps REAL,
    hard_faults REAL,
    vram_local INTEGER,
    vram_ded INTEGER,
    vram_shared INTEGER,
    gpu_pct REAL,
    gpu_3d REAL,
    gpu_compute REAL,
    gpu_copy REAL,
    gpu_sm REAL,
    state_flags INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(frame_id, proc_id)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS rollups (
    bucket_ts INTEGER NOT NULL,
    tab TEXT NOT NULL,
    sample_count INTEGER NOT NULL,
    cpu_util_avg REAL,
    cpu_util_max REAL,
    cpu_busy_avg REAL,
    cpu_busy_max REAL,
    cpu_mhz_avg REAL,
    ready_q_max REAL,
    ram_used_max INTEGER,
    ram_total INTEGER,
    commit_used_max INTEGER,
    commit_limit INTEGER,
    page_reads_max REAL,
    disk_read_max REAL,
    disk_write_max REAL,
    disk_lat_max REAL,
    net_rx_max REAL,
    net_tx_max REAL,
    gpu_util_max REAL,
    gpu_mem_max INTEGER,
    gpu_mem_total INTEGER,
    gpu_temp_max REAL,
    gpu_power_max REAL,
    spike_score REAL NOT NULL DEFAULT 0.0,
    spike_tags TEXT NOT NULL DEFAULT '',
    PRIMARY KEY(bucket_ts, tab)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS rollup_procs (
    bucket_ts INTEGER NOT NULL,
    tab TEXT NOT NULL,
    proc_id INTEGER NOT NULL,
    cpu_max REAL,
    mem_max INTEGER,
    vram_max INTEGER,
    io_max REAL,
    handles_max INTEGER,
    threads_max INTEGER,
    gpu_max REAL,
    PRIMARY KEY(bucket_ts, tab, proc_id)
) WITHOUT ROWID;
"""

_FRAME_INSERT_SQL = (
    "INSERT INTO frames ("
    "ts, mono_ns, tab, is_keyframe, "
    + ", ".join(_SENSOR_KEYS)
    + ", gap_before, lps_json, spike_score, spike_tags"
    ") VALUES ("
    + ", ".join("?" for _ in range(len(_SENSOR_KEYS) + 8))
    + ")"
)

_PROC_SAMPLE_INSERT_SQL = (
    "INSERT OR REPLACE INTO proc_samples ("
    "frame_id, proc_id, "
    + ", ".join(_PROC_SAMPLE_COLS)
    + ", state_flags"
    ") VALUES ("
    + ", ".join("?" for _ in range(len(_PROC_SAMPLE_COLS) + 3))
    + ")"
)

# Secret redaction mirrors gpuwatch_shared.py without importing third-party rich.
_SECRET_NAME = (
    r"(?:[\w.-]{0,64}[-_.])?(?:(?:db|sql)?pass(?:word|wd|phrase)?|pwd|"
    r"(?:access|refresh|auth|bearer|session|id)?[-_]?token|(?:x[-_]?)?api[-_]?key|"
    r"(?:client[-_]?)?secrets?(?:[-_]?key)?|private[-_]?key|cred(?:ential)?s?|jwt|"
    r"authorization|cookie|session[-_]?id|connection[-_]?string)"
)
_SECRET_VALUE = re.compile(
    r"""(?ix)(?<![\w.])(?P<key>[-/]{0,2}"""
    + _SECRET_NAME
    + r"""["']?(?:\s*[:=]\s*|\s+)(?:Bearer\s+|Basic\s+)?)"""
    r"""(?:"[^"]*"|'[^']*'|[^\s;&,]+)"""
)
_INLINE_SECRET = re.compile(
    r"""(?i)\b(?:bearer\s+\S+|sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[\w-]{12,}|"""
    r"""github_pat_[\w-]+|eyJ[\w-]+\.[\w-]+\.[\w-]+|AKIA[A-Z0-9]{16})"""
)
_URL_LOGIN = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]{0,20}://)[^/\s@]+@")
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def default_record_path() -> Path:
    """Return the default WAL flight-recorder path under LOCALAPPDATA (or temp)."""
    base = os.environ.get("LOCALAPPDATA")
    if base:
        return Path(base) / "gpuwatch" / "flight-recorder.sqlite"
    return Path(tempfile.gettempdir()) / "gpuwatch" / "flight-recorder.sqlite"


def _num(value) -> float | None:
    if value is None:
        return None
    t = type(value)
    if t is float:
        return value if math.isfinite(value) else None
    if t is int:
        return float(value)
    if t is bool:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _int(value) -> int | None:
    if value is None:
        return None
    t = type(value)
    if t is int:
        return value
    if t is float:
        return int(round(value)) if math.isfinite(value) else None
    if t is bool:
        return None
    num = _num(value)
    return int(round(num)) if num is not None else None


def _redact(text: str) -> str:
    text = _CONTROL_CHARS.sub(" ", text)
    text = _URL_LOGIN.sub(r"\1[redacted]@", text)
    text = _SECRET_VALUE.sub(r"\g<key>[redacted]", text)
    return _INLINE_SECRET.sub("[redacted]", text)


def _format_cmdline(raw) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, (list, tuple)):
        if not raw:
            return None
        joined = " ".join(str(part) for part in raw if part is not None)
    elif isinstance(raw, str):
        joined = raw
    else:
        joined = str(raw)
    joined = joined.strip()
    if not joined:
        return None
    cleaned = _redact(joined)
    if len(cleaned) > _MAX_CMDLINE_LEN:
        return cleaned[: _MAX_CMDLINE_LEN - 3] + "..."
    return cleaned


def _format_stack(raw) -> str:
    if not raw:
        return ""
    if isinstance(raw, str):
        items = [part.strip() for part in raw.split(",")]
    elif isinstance(raw, (list, tuple, set)):
        items = [str(part).strip() for part in raw if part is not None]
    else:
        return ""
    clean = []
    seen = set()
    for item in items:
        if not item or item == "?" or item in seen:
            continue
        seen.add(item)
        clean.append(item)
    return ",".join(clean)


def _fallback_description(name: str, cmdline: str | None, exe: str | None) -> str:
    if cmdline:
        parts = cmdline.split()
        if len(parts) > 1:
            summary = " ".join(parts[1:])
            return summary if len(summary) <= 110 else summary[:107] + "..."
    if exe:
        return exe
    return name


def _parse_tags(raw: str | None) -> list[str]:
    if not raw:
        return []
    return [tag for tag in raw.split(",") if tag]


def _merge_tags(tag_strings) -> str:
    seen = set()
    for raw in tag_strings:
        if not raw:
            continue
        for tag in raw.split(","):
            if tag:
                seen.add(tag)
    if not seen:
        return ""
    ordered = [tag for tag in _SPIKE_TAG_ORDER if tag in seen]
    extras = sorted(seen.difference(_SPIKE_TAG_ORDER))
    return ",".join(ordered + extras)


def _pct(used, total) -> float | None:
    if used is None or not total or total <= 0:
        return None
    return round(100.0 * float(used) / float(total), 2)


def _sample_is_active(sample: tuple) -> bool:
    # Tuple order matches _PROC_SAMPLE_COLS:
    # 0:cpu 1:kernel 2:mem 3:ws 4:commit_bytes 5:threads 6:handles
    # 7:io_bps 8:read_bps 9:write_bps 10:hard_faults
    # 11:vram_local 12:vram_ded 13:vram_shared 14:gpu_pct ...
    cpu = sample[0]
    io_bps = sample[7]
    hard_faults = sample[10]
    gpu_pct = sample[14]
    return (
        (cpu is not None and cpu >= 0.2)
        or (gpu_pct is not None and gpu_pct >= 0.5)
        or (io_bps is not None and io_bps >= 4096.0)
        or (hard_faults is not None and hard_faults >= 1.0)
    )


def _sample_materially_changed(prev: tuple, curr: tuple) -> bool:
    # Check CPU, GPU%, RAM, VRAM local/shared, handles, threads, and active->idle transition.
    if _sample_is_active(prev) and not _sample_is_active(curr):
        return True
    p_cpu, c_cpu = prev[0], curr[0]
    if (p_cpu is None) != (c_cpu is None) and ((p_cpu or 0.0) >= 1.0 or (c_cpu or 0.0) >= 1.0):
        return True
    if p_cpu is not None and c_cpu is not None and abs(c_cpu - p_cpu) >= 1.0:
        return True

    p_gpu, c_gpu = prev[14], curr[14]
    if (p_gpu is None) != (c_gpu is None) and ((p_gpu or 0.0) >= 2.0 or (c_gpu or 0.0) >= 2.0):
        return True
    if p_gpu is not None and c_gpu is not None and abs(c_gpu - p_gpu) >= 2.0:
        return True

    p_mem = prev[2] if prev[2] is not None else prev[3]
    c_mem = curr[2] if curr[2] is not None else curr[3]
    if p_mem is not None and c_mem is not None and abs(c_mem - p_mem) >= 4 * _MIB:
        return True

    p_vloc = prev[11] if prev[11] is not None else prev[12]
    c_vloc = curr[11] if curr[11] is not None else curr[12]
    if p_vloc is not None and c_vloc is not None and abs(c_vloc - p_vloc) >= 4 * _MIB:
        return True

    p_vsh, c_vsh = prev[13], curr[13]
    if p_vsh is not None and c_vsh is not None and abs(c_vsh - p_vsh) >= 8 * _MIB:
        return True

    p_hnd, c_hnd = prev[6], curr[6]
    if p_hnd is not None and c_hnd is not None and abs(c_hnd - p_hnd) >= 10:
        return True

    p_thr, c_thr = prev[5], curr[5]
    if p_thr is not None and c_thr is not None and abs(c_thr - p_thr) >= 2:
        return True

    p_io, c_io = prev[7], curr[7]
    if p_io is not None and c_io is not None and abs(c_io - p_io) >= 4096.0:
        return True

    return False


def _sample_rank(sample: tuple) -> float:
    cpu = sample[0] or 0.0
    mem = sample[2] if sample[2] is not None else (sample[3] or 0)
    threads = sample[5] or 0
    handles = sample[6] or 0
    io_bps = sample[7] or 0.0
    hard = sample[10] or 0.0
    vram_local = sample[11] if sample[11] is not None else (sample[12] or 0)
    vram_shared = sample[13] or 0
    gpu_pct = sample[14] or 0.0
    return (
        cpu * 10.0
        + gpu_pct * 10.0
        + (vram_local + 0.5 * vram_shared) / (16.0 * _MIB)
        + io_bps / (256.0 * 1024.0)
        + hard * 5.0
        + mem / (64.0 * _MIB)
        + handles / 1000.0
        + threads / 100.0
    )


def _rollup_proc_rank(metrics: tuple) -> float:
    # (cpu_max, mem_max, vram_max, io_max, handles_max, threads_max, gpu_max)
    cpu, mem, vram, io_bps, handles, threads, gpu = metrics
    return (
        (cpu or 0.0) * 10.0
        + (gpu or 0.0) * 10.0
        + (vram or 0) / (16.0 * _MIB)
        + (io_bps or 0.0) / (256.0 * 1024.0)
        + (mem or 0) / (64.0 * _MIB)
        + (handles or 0) / 1000.0
        + (threads or 0) / 100.0
    )


def _compute_spike(sensors: dict, prev_sensors: dict | None, logical_cores: int) -> tuple[float, str]:
    """Compute honest, low-noise spike score and canonical tags."""
    score = 0.0
    tags = []
    prev = prev_sensors or {}

    # CPU
    cpu_util = sensors.get("cpu_util")
    cpu_busy = sensors.get("cpu_busy")
    prev_util = prev.get("cpu_util")
    prev_busy = prev.get("cpu_busy")
    cpu_sev = 0.0
    if cpu_util is not None and cpu_util >= 85.0:
        cpu_sev = max(cpu_sev, 1.0 + (cpu_util - 85.0) / 15.0)
    if cpu_util is not None and prev_util is not None and (cpu_util - prev_util) >= 25.0:
        cpu_sev = max(cpu_sev, 1.0 + (cpu_util - prev_util - 25.0) / 25.0)
    if cpu_busy is not None and cpu_busy >= 85.0:
        cpu_sev = max(cpu_sev, 1.0 + (cpu_busy - 85.0) / 15.0)
    if cpu_busy is not None and prev_busy is not None and (cpu_busy - prev_busy) >= 25.0:
        cpu_sev = max(cpu_sev, 1.0 + (cpu_busy - prev_busy - 25.0) / 25.0)
    if cpu_sev > 0.0:
        score += cpu_sev
        tags.append("CPU")

    # READYQ
    ready_q = sensors.get("ready_q")
    ready_thresh = max(4, (logical_cores or 8) // 2)
    if ready_q is not None and ready_q >= ready_thresh:
        score += 1.0 + (ready_q - ready_thresh) / max(1.0, float(ready_thresh))
        tags.append("READYQ")

    # DISK
    disk_lat = sensors.get("disk_lat_ms")
    d_read = sensors.get("disk_read_bps")
    d_write = sensors.get("disk_write_bps")
    disk_total = (d_read or 0.0) + (d_write or 0.0) if (d_read is not None or d_write is not None) else None
    disk_sev = 0.0
    if disk_lat is not None and disk_lat >= 25.0:
        disk_sev = max(disk_sev, 1.0 + (disk_lat - 25.0) / 25.0)
    if disk_total is not None and disk_total >= 250.0 * _MIB:
        disk_sev = max(disk_sev, 1.0 + (disk_total - 250.0 * _MIB) / (250.0 * _MIB))
    if disk_sev > 0.0:
        score += disk_sev
        tags.append("DISK")

    # FAULTS
    page_reads = sensors.get("page_reads_s")
    if page_reads is not None and page_reads >= 200.0:
        score += 1.0 + (page_reads - 200.0) / 200.0
        tags.append("FAULTS")

    # RAM
    ram_used = sensors.get("ram_used")
    ram_total = sensors.get("ram_total")
    prev_ram = prev.get("ram_used")
    ram_sev = 0.0
    if ram_used is not None and prev_ram is not None and (ram_used - prev_ram) >= 512 * _MIB:
        ram_sev = max(ram_sev, 1.0 + (ram_used - prev_ram - 512 * _MIB) / (512.0 * _MIB))
    if ram_used is not None and ram_total and ram_total > 0:
        ram_pct = 100.0 * ram_used / ram_total
        if ram_pct >= 92.0:
            ram_sev = max(ram_sev, 1.0 + (ram_pct - 92.0) / 8.0)
    if ram_sev > 0.0:
        score += ram_sev
        tags.append("RAM")

    # VRAM
    vram_used = sensors.get("gpu_mem_used")
    vram_total = sensors.get("gpu_mem_total")
    prev_vram = prev.get("gpu_mem_used")
    vram_sev = 0.0
    if vram_used is not None and prev_vram is not None and (vram_used - prev_vram) >= 256 * _MIB:
        vram_sev = max(vram_sev, 1.0 + (vram_used - prev_vram - 256 * _MIB) / (256.0 * _MIB))
    if vram_used is not None and vram_total and vram_total > 0:
        vram_pct = 100.0 * vram_used / vram_total
        if vram_pct >= 90.0:
            vram_sev = max(vram_sev, 1.0 + (vram_pct - 90.0) / 10.0)
    if vram_sev > 0.0:
        score += vram_sev
        tags.append("VRAM")

    # GPU
    gpu_util = sensors.get("gpu_util")
    prev_gpu = prev.get("gpu_util")
    gpu_copy = sensors.get("gpu_copy_max")
    gpu_sev = 0.0
    if gpu_util is not None and prev_gpu is not None and (gpu_util - prev_gpu) >= 40.0:
        gpu_sev = max(gpu_sev, 1.0 + (gpu_util - prev_gpu - 40.0) / 40.0)
    if gpu_copy is not None and gpu_copy >= 50.0:
        gpu_sev = max(gpu_sev, 1.0 + (gpu_copy - 50.0) / 50.0)
    if gpu_sev > 0.0:
        score += gpu_sev
        tags.append("GPU")

    return round(score, 3), ",".join(tags)


def _extract_lps_json(raw_lps) -> str | None:
    if not raw_lps:
        return None
    compact = []
    for idx, item in enumerate(raw_lps):
        if isinstance(item, dict):
            lp_idx = _int(item.get("index"))
            if lp_idx is None:
                lp_idx = idx
            busy_val = _num(item.get("busy"))
            busy_int = int(round(busy_val)) if busy_val is not None else None
            parked = 1 if item.get("parked") else 0
            compact.append([lp_idx, busy_int, parked])
        elif isinstance(item, (list, tuple)) and len(item) >= 3:
            lp_idx = _int(item[0])
            if lp_idx is None:
                lp_idx = idx
            busy_val = _num(item[1])
            busy_int = int(round(busy_val)) if busy_val is not None else None
            parked = 1 if item[2] else 0
            compact.append([lp_idx, busy_int, parked])
    if not compact:
        return None
    return json.dumps(compact, separators=(",", ":"))


def _extract_sensors(packet: dict, tab: str) -> tuple[dict, str | None, dict]:
    """Extract normalized sensor dict, lps_json, and meta updates from a live packet."""
    sensors = dict.fromkeys(_SENSOR_KEYS, None)
    sensors["sample_ms"] = _num(packet.get("sample_ms"))
    lps_json = None
    meta_updates = {}

    if tab == "cpu":
        sys_data = packet.get("system") or {}
        gpu_data = packet.get("gpu") or {}
        sensors["cpu_util"] = _num(sys_data.get("utility"))
        sensors["cpu_busy"] = _num(sys_data.get("busy"))
        sensors["cpu_user"] = _num(sys_data.get("user"))
        sensors["cpu_kernel"] = _num(sys_data.get("kernel"))
        sensors["cpu_dpc"] = _num(sys_data.get("dpc"))
        sensors["cpu_isr"] = _num(sys_data.get("isr"))
        sensors["cpu_mhz"] = _num(sys_data.get("actual_mhz"))
        sensors["ready_q"] = _num(sys_data.get("queue"))
        sensors["ctx_s"] = _num(sys_data.get("context_s"))
        sensors["calls_s"] = _num(sys_data.get("calls_s"))
        sensors["irq_s"] = _num(sys_data.get("irq_s"))
        sensors["dpc_s"] = _num(sys_data.get("dpc_s"))
        sensors["proc_count"] = _int(sys_data.get("processes"))
        sensors["thread_count"] = _int(sys_data.get("threads"))
        sensors["handle_count"] = _int(sys_data.get("handles"))
        sensors["ram_used"] = _int(sys_data.get("used"))
        sensors["ram_total"] = _int(sys_data.get("total"))
        sensors["ram_standby"] = _int(sys_data.get("standby"))
        sensors["ram_modified"] = _int(sys_data.get("modified"))
        sensors["ram_free"] = _int(sys_data.get("free"))
        sensors["commit_used"] = _int(sys_data.get("commit"))
        sensors["commit_limit"] = _int(sys_data.get("commit_limit"))
        sensors["np_pool"] = _int(sys_data.get("nonpaged"))
        sensors["p_pool"] = _int(sys_data.get("paged"))
        sensors["page_reads_s"] = _num(sys_data.get("page_reads_s"))
        sensors["disk_read_bps"] = _num(sys_data.get("read_bps"))
        sensors["disk_write_bps"] = _num(sys_data.get("write_bps"))
        sensors["disk_lat_ms"] = _num(sys_data.get("latency_ms"))
        sensors["disk_queue"] = _num(sys_data.get("disk_queue"))
        busiest = sys_data.get("busiest_disk")
        sensors["busiest_disk"] = str(busiest) if busiest is not None else None
        sensors["busiest_pct"] = _num(sys_data.get("active_pct"))
        sensors["net_rx_bps"] = _num(sys_data.get("rx_bps"))
        sensors["net_tx_bps"] = _num(sys_data.get("tx_bps"))
        sensors["gpu_util"] = _num(gpu_data.get("util"))
        sensors["gpu_mem_used"] = _int(gpu_data.get("used"))
        sensors["gpu_mem_total"] = _int(gpu_data.get("total"))
        sensors["gpu_temp"] = _num(gpu_data.get("temp"))
        sensors["gpu_power"] = _num(gpu_data.get("power"))
        lps_json = _extract_lps_json(sys_data.get("lps"))

        if sys_data.get("host"):
            meta_updates["host"] = str(sys_data["host"])
        if sys_data.get("brand"):
            meta_updates["cpu_brand"] = str(sys_data["brand"])
        if sys_data.get("logical"):
            logical = _int(sys_data.get("logical"))
            if logical and logical > 0:
                meta_updates["logical_cores"] = str(logical)
    else:
        sample = packet.get("sample") or {}
        static = packet.get("static") or {}
        sys_data = packet.get("system") or {}
        rows = packet.get("rows") or ()

        sensors["cpu_util"] = _num(sys_data.get("cpu_percent"))
        sensors["ram_used"] = _int(sys_data.get("ram_used"))
        sensors["ram_total"] = _int(sys_data.get("ram_total"))
        sensors["gpu_util"] = _num(sample.get("util_gpu"))
        sensors["gpu_mem_used"] = _int(sample.get("mem_used"))
        sensors["gpu_mem_total"] = _int(sample.get("mem_total"))
        sensors["gpu_temp"] = _num(sample.get("temp"))

        pw_mw = _num(sample.get("power_instant"))
        if pw_mw is None:
            pw_mw = _num(sample.get("power"))
        if pw_mw is None:
            pw_mw = _num(sample.get("power_avg"))
        if pw_mw is not None:
            sensors["gpu_power"] = round(pw_mw / 1000.0, 2)
        else:
            sensors["gpu_power"] = _num(sample.get("power_energy_avg"))

        copy_vals = []
        d3d_vals = []
        comp_vals = []
        local_sum = 0
        shared_sum = 0
        saw_local = False
        saw_shared = False
        for row in rows:
            eng = row.get("eng") or {}
            c_val = _num(eng.get("Copy"))
            if c_val is not None:
                copy_vals.append(c_val)
            d_val = _num(eng.get("3D"))
            if d_val is not None:
                d3d_vals.append(d_val)
            k_val = _num(eng.get("Compute"))
            if k_val is not None:
                comp_vals.append(k_val)
            if not row.get("bogus"):
                loc = _int(row.get("local"))
                if loc is not None:
                    local_sum += loc
                    saw_local = True
            sh = _int(row.get("sh"))
            if sh is not None:
                shared_sum += sh
                saw_shared = True

        sensors["gpu_copy_max"] = max(copy_vals) if copy_vals else None
        sensors["gpu_3d_max"] = max(d3d_vals) if d3d_vals else None
        sensors["gpu_compute_max"] = max(comp_vals) if comp_vals else None

        pkt_sh = _int(packet.get("sh_sum"))
        sensors["gpu_shared_sum"] = pkt_sh if pkt_sh is not None else (shared_sum if saw_shared else None)
        pkt_loc = _int(packet.get("ded_sum"))
        sensors["gpu_local_sum"] = pkt_loc if pkt_loc is not None else (local_sum if saw_local else None)

        if static.get("name"):
            meta_updates["gpu_name"] = str(static["name"])

    return sensors, lps_json, meta_updates


def _raw_stack_sig(raw_stack) -> int | None:
    if not raw_stack:
        return None
    if type(raw_stack) is tuple:
        return hash(raw_stack)
    if type(raw_stack) is str:
        return hash(raw_stack)
    if isinstance(raw_stack, (list, set)):
        return hash(tuple(raw_stack))
    return hash(str(raw_stack))


def _raw_desc_sig(raw_desc) -> tuple[int, int] | None:
    if not raw_desc:
        return None
    s = raw_desc if type(raw_desc) is str else str(raw_desc)
    return (len(s), hash(s))


def _extract_proc_sample(row: dict, tab: str) -> tuple[tuple[int, float], int, float | None, tuple] | None:
    """Lightweight numeric/identity extraction with zero regex or string formatting."""
    pid = _int(row.get("pid"))
    if pid is None:
        return None
    entry = row.get("e")
    created_raw = row.get("created")
    if created_raw is None and entry:
        created_raw = entry.get("created")
    created = _num(created_raw)
    created_key = created if created is not None else -1.0

    if tab == "cpu":
        sample = (
            _num(row.get("cpu")),
            _num(row.get("kernel")),
            _int(row.get("mem")),
            _int(row.get("ws")),
            _int(row.get("commit")),
            _int(row.get("threads")),
            _int(row.get("handles")),
            _num(row.get("io")),
            _num(row.get("read")),
            _num(row.get("write")),
            _num(row.get("hard")),
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
        )
    else:
        entry = entry or {}
        eng = row.get("eng") or {}
        pu = row.get("pu") or {}
        rss = _int(entry.get("rss"))
        bogus = bool(row.get("bogus"))
        ded_bad = bool(row.get("ded_bad"))
        vram_local = None if bogus else _int(row.get("local"))
        if vram_local is None and not bogus:
            vram_local = _int(row.get("nvml_mem"))
        vram_ded = None if (bogus or ded_bad) else _int(row.get("ded"))
        sample = (
            _num(entry.get("cpu")),
            None,
            rss,
            rss,
            None,
            _int(entry.get("threads")),
            None,
            None,
            None,
            None,
            None,
            vram_local,
            vram_ded,
            _int(row.get("sh")),
            _num(row.get("gpu")),
            _num(eng.get("3D")),
            _num(eng.get("Compute")),
            _num(eng.get("Copy")),
            _num(pu.get("sm")),
        )

    return (pid, created_key), pid, created, sample


def _extract_proc_meta(row: dict, pid: int, created: float | None, created_key: float) -> dict:
    """Format and redact process metadata strings on demand (cache miss or enrichment)."""
    entry = row.get("e") or {}
    name = row.get("name") or entry.get("name") or f"pid {pid}"
    name = str(name)
    exe_raw = entry.get("exe") if entry.get("exe") is not None else row.get("exe")
    exe = str(exe_raw) if exe_raw else None
    cmdline = _format_cmdline(entry.get("cmdline") if entry.get("cmdline") is not None else row.get("cmdline"))
    stack_raw = entry.get("stack") if entry.get("stack") is not None else row.get("stack")
    stack = _format_stack(stack_raw)
    desc_raw = entry.get("description") if entry.get("description") is not None else row.get("description")
    description = _redact(str(desc_raw).strip()) if desc_raw else _fallback_description(name, cmdline, exe)
    return {
        "pid": pid,
        "created_key": created_key,
        "created": created,
        "name": name,
        "exe": exe,
        "cmdline": cmdline,
        "stack": stack,
        "description": description,
        "raw_desc_sig": _raw_desc_sig(desc_raw),
        "raw_stack_sig": _raw_stack_sig(stack_raw),
    }


def _needs_meta_enrichment(row: dict, cached: list) -> bool:
    """O(1) zero-regex check for whether a cached proc_meta row received new metadata."""
    entry = row.get("e") or {}
    cached_name = cached[1]
    if not cached_name or cached_name.startswith(("pid ", "(exited ")):
        raw_name = row.get("name") or entry.get("name")
        if raw_name and str(raw_name) != cached_name:
            return True
    if not cached[2]:
        raw_exe = entry.get("exe") if entry.get("exe") is not None else row.get("exe")
        if raw_exe:
            return True
    if not cached[3]:
        raw_cmd = entry.get("cmdline") if entry.get("cmdline") is not None else row.get("cmdline")
        if raw_cmd:
            return True
    raw_stack = entry.get("stack") if entry.get("stack") is not None else row.get("stack")
    if raw_stack and _raw_stack_sig(raw_stack) != cached[8]:
        return True
    raw_desc = entry.get("description") if entry.get("description") is not None else row.get("description")
    if raw_desc and _raw_desc_sig(raw_desc) != cached[7]:
        return True
    return False


def _sample_to_process_dict(proc_id: int, meta: dict, sample: tuple, *, spawned: bool, exited: bool) -> dict:
    stack_str = meta.get("stack") or ""
    return {
        "proc_id": proc_id,
        "pid": meta["pid"],
        "created": meta["created"],
        "name": meta["name"],
        "exe": meta["exe"],
        "cmdline": meta["cmdline"],
        "stack": [s for s in stack_str.split(",") if s],
        "description": meta["description"] or "",
        "cpu": sample[0],
        "kernel": sample[1],
        "mem": sample[2],
        "ws": sample[3],
        "commit": sample[4],
        "threads": sample[5],
        "handles": sample[6],
        "io": sample[7],
        "read": sample[8],
        "write": sample[9],
        "hard": sample[10],
        "vram_local": sample[11],
        "vram_ded": sample[12],
        "vram_shared": sample[13],
        "gpu": sample[14],
        "gpu_3d": sample[15],
        "gpu_compute": sample[16],
        "gpu_copy": sample[17],
        "gpu_sm": sample[18],
        "spawned": spawned,
        "exited": exited,
    }


def _sub_opt(after, before):
    if after is None or before is None:
        return None
    return after - before


def _neg_opt(value):
    return -value if value is not None else None


def _proc_mem(proc: dict) -> int | None:
    return proc.get("mem") if proc.get("mem") is not None else proc.get("ws")


def _proc_vram(proc: dict) -> int | None:
    return proc.get("vram_local") if proc.get("vram_local") is not None else proc.get("vram_ded")


def diff_frames(
    before_frame: dict | None,
    after_frame: dict | None,
    *,
    limit: int = 12,
    exited_ids: set[int] | None = None,
) -> dict:
    """Compute sensor deltas and ranked process changes between two reconstructed frames."""
    before_ts = before_frame.get("ts") if before_frame else None
    after_ts = after_frame.get("ts") if after_frame else None
    dt = (after_ts - before_ts) if (before_ts is not None and after_ts is not None) else None

    tab_mismatch = (
        before_frame is not None
        and after_frame is not None
        and before_frame.get("tab") is not None
        and after_frame.get("tab") is not None
        and before_frame.get("tab") != after_frame.get("tab")
    )
    if tab_mismatch:
        return {
            "before_ts": before_ts,
            "after_ts": after_ts,
            "dt": round(dt, 3) if dt is not None else None,
            "sensors": {},
            "changes": [],
            "spawned_count": 0,
            "exited_count": 0,
            "tab_mismatch": True,
        }

    b_sens = (before_frame or {}).get("sensors") or {}
    a_sens = (after_frame or {}).get("sensors") or {}
    sensor_keys = list(_SENSOR_KEYS)
    for extra in list(b_sens.keys()) + list(a_sens.keys()):
        if extra not in sensor_keys:
            sensor_keys.append(extra)

    sensors_diff = {}
    for key in sensor_keys:
        bv = b_sens.get(key)
        av = a_sens.get(key)
        if (
            bv is not None
            and av is not None
            and isinstance(bv, (int, float))
            and isinstance(av, (int, float))
            and not isinstance(bv, bool)
            and not isinstance(av, bool)
        ):
            delta = av - bv
        else:
            delta = None
        sensors_diff[key] = {"before": bv, "after": av, "delta": delta}

    before_procs = {p["proc_id"]: p for p in ((before_frame or {}).get("processes") or ())}
    after_procs = {p["proc_id"]: p for p in ((after_frame or {}).get("processes") or ())}
    after_exited = {p["proc_id"]: p for p in ((after_frame or {}).get("exited") or ())}

    tier_mismatch = (
        before_frame is not None
        and after_frame is not None
        and before_frame.get("tier") is not None
        and after_frame.get("tier") is not None
        and before_frame.get("tier") != after_frame.get("tier")
    )
    after_capped = len(after_procs) >= MAX_KEYFRAME_PROCS - 5 or (
        after_frame is not None and after_frame.get("tier") == "10s"
    )

    changes = []
    spawned_count = 0
    exited_count = 0

    if before_frame is not None and after_frame is not None:
        all_ids = set(before_procs) | set(after_procs) | set(after_exited)
        for proc_id in all_ids:
            bp = before_procs.get(proc_id)
            ap = after_procs.get(proc_id)
            ep = after_exited.get(proc_id)

            if ap is not None and bp is None:
                a_mem = _proc_mem(ap)
                a_vram = _proc_vram(ap)
                created = ap.get("created")
                if created is not None and before_ts is not None:
                    is_spawn = created > (before_ts - 1.5)
                elif tier_mismatch or after_capped:
                    is_spawn = bool(ap.get("spawned"))
                else:
                    is_spawn = True

                if is_spawn:
                    status = "spawned"
                    spawned_count += 1
                    d_cpu = ap.get("cpu")
                    d_mem = a_mem
                    d_vram = a_vram
                    d_io = ap.get("io")
                    d_handles = ap.get("handles")
                    d_threads = ap.get("threads")
                    d_gpu = ap.get("gpu")
                else:
                    # Pre-existing process that entered the top-K window or woke from idle.
                    if tier_mismatch:
                        continue
                    status = "changed"
                    d_cpu = ap.get("cpu")
                    d_io = ap.get("io")
                    d_gpu = ap.get("gpu")
                    d_mem = None
                    d_vram = None
                    d_handles = None
                    d_threads = None
                cur_cpu, cur_mem, cur_vram, cur_io = ap.get("cpu"), a_mem, a_vram, ap.get("io")
                src = ap
            elif ap is None and (bp is not None or ep is not None):
                in_after_exited = ep is not None
                in_exited_ids = exited_ids is not None and proc_id in exited_ids
                if tier_mismatch:
                    confirmed_exit = in_after_exited or in_exited_ids
                elif exited_ids is not None:
                    confirmed_exit = in_after_exited or in_exited_ids
                else:
                    confirmed_exit = in_after_exited or not after_capped
                if not confirmed_exit:
                    continue
                status = "exited"
                exited_count += 1
                ref = bp if bp is not None else ep
                b_mem = _proc_mem(ref)
                b_vram = _proc_vram(ref)
                d_cpu = _neg_opt(ref.get("cpu"))
                d_mem = _neg_opt(b_mem)
                d_vram = _neg_opt(b_vram)
                d_io = _neg_opt(ref.get("io"))
                d_handles = _neg_opt(ref.get("handles"))
                d_threads = _neg_opt(ref.get("threads"))
                d_gpu = _neg_opt(ref.get("gpu"))
                cur_cpu = 0.0 if ref.get("cpu") is not None else None
                cur_mem = 0 if b_mem is not None else None
                cur_vram = 0 if b_vram is not None else None
                cur_io = 0.0 if ref.get("io") is not None else None
                src = ref
            elif ap is not None and bp is not None:
                status = "changed"
                b_mem, a_mem = _proc_mem(bp), _proc_mem(ap)
                b_vram, a_vram = _proc_vram(bp), _proc_vram(ap)
                d_cpu = _sub_opt(ap.get("cpu"), bp.get("cpu"))
                d_mem = _sub_opt(a_mem, b_mem)
                d_vram = _sub_opt(a_vram, b_vram)
                d_io = _sub_opt(ap.get("io"), bp.get("io"))
                d_handles = _sub_opt(ap.get("handles"), bp.get("handles"))
                d_threads = _sub_opt(ap.get("threads"), bp.get("threads"))
                d_gpu = _sub_opt(ap.get("gpu"), bp.get("gpu"))
                cur_cpu, cur_mem, cur_vram, cur_io = ap.get("cpu"), a_mem, a_vram, ap.get("io")
                src = ap
            else:
                continue

            score = (
                abs(d_cpu or 0.0) * 3.0
                + abs(d_gpu or 0.0) * 3.0
                + abs(d_vram or 0) / (16.0 * _MIB) * 2.5
                + abs(d_mem or 0) / (32.0 * _MIB) * 2.0
                + abs(d_io or 0.0) / float(_MIB) * 1.5
                + abs(d_handles or 0) / 50.0
                + abs(d_threads or 0) / 4.0
            )
            if status in ("spawned", "exited"):
                score += 5.0
            elif score < 0.05:
                continue

            changes.append({
                "proc_id": proc_id,
                "pid": src["pid"],
                "created": src.get("created"),
                "name": src.get("name") or f"pid {src['pid']}",
                "description": src.get("description") or "",
                "status": status,
                "d_cpu": round(d_cpu, 3) if d_cpu is not None else None,
                "d_mem": d_mem,
                "d_vram": d_vram,
                "d_io": round(d_io, 2) if d_io is not None else None,
                "d_handles": d_handles,
                "d_threads": d_threads,
                "d_gpu": round(d_gpu, 3) if d_gpu is not None else None,
                "cpu": cur_cpu,
                "mem": cur_mem,
                "vram": cur_vram,
                "io": cur_io,
                "score": round(score, 3),
            })

        changes.sort(key=lambda item: (-item["score"], item["name"].lower(), item["pid"]))
        if limit is not None and limit >= 0:
            changes = changes[:limit]
    elif after_frame is not None:
        spawned_count = sum(1 for p in after_procs.values() if p.get("spawned"))
        exited_count = len(after_exited)

    return {
        "before_ts": before_ts,
        "after_ts": after_ts,
        "dt": round(dt, 3) if dt is not None else None,
        "sensors": sensors_diff,
        "changes": changes,
        "spawned_count": spawned_count,
        "exited_count": exited_count,
        "tab_mismatch": False,
    }


def find_baseline_entry(
    timeline_entries: list[dict],
    target_index: int,
    window_seconds: float = 10.0,
) -> dict | None:
    """Find the best prior same-tab timeline entry roughly window_seconds before target_index."""
    if not timeline_entries or target_index <= 0 or target_index >= len(timeline_entries):
        return None
    target = timeline_entries[target_index]
    target_ts = target["ts"]
    target_tab = target.get("tab")
    desired_ts = target_ts - float(window_seconds)

    same_tab = [
        entry for entry in timeline_entries[:target_index] if entry.get("tab") == target_tab
    ]
    if not same_tab:
        return None

    return min(
        same_tab,
        key=lambda entry: (
            abs(entry["ts"] - desired_ts),
            0 if entry["ts"] <= desired_ts else 1,
            -entry["ts"],
        ),
    )


class FlightRecorder:
    """Thread-safe, tiered SQLite flight recorder for GPUWatch / CPUWatch."""

    diff_frames = staticmethod(diff_frames)
    find_baseline_entry = staticmethod(find_baseline_entry)

    def __init__(
        self,
        db_path=None,
        *,
        high_res_seconds: float = DEFAULT_HIGH_RES_SECONDS,
        rollup_seconds: float = DEFAULT_ROLLUP_SECONDS,
        rollup_bucket_seconds: int = DEFAULT_ROLLUP_BUCKET_SECONDS,
        max_db_bytes: int = DEFAULT_MAX_DB_BYTES,
        readonly: bool = False,
    ):
        if high_res_seconds <= 0:
            raise ValueError("high_res_seconds must be positive")
        if rollup_seconds < 0:
            raise ValueError("rollup_seconds must be non-negative")
        if rollup_bucket_seconds < 1:
            raise ValueError("rollup_bucket_seconds must be >= 1")
        if max_db_bytes <= 0:
            raise ValueError("max_db_bytes must be positive")

        self.high_res_seconds = float(high_res_seconds)
        self.rollup_seconds = float(rollup_seconds)
        self.rollup_bucket_seconds = int(rollup_bucket_seconds)
        self.max_db_bytes = int(max_db_bytes)

        self._lock = threading.RLock()
        self._closed = False
        self._meta: dict[str, str] = {}
        self._stats_cache: dict | None = None
        # (pid, created_key) -> [proc_id, name, exe, cmdline, stack, description, last_ts, raw_desc_sig, raw_stack_sig]
        self._proc_cache: dict[tuple[int, float], list] = {}
        self._prev_sensors: dict[str, dict] = {}
        self._prev_tracked: dict[str, dict[int, tuple]] = {}
        self._prev_tracked_keys: dict[str, dict[int, tuple[int, float]]] = {}
        self._prev_live_keys: dict[str, set[tuple[int, float]]] = {}
        self._tab_since_keyframe: dict[str, int] = {}
        self._force_keyframe_tabs: set[str] = set()
        self._last_tab: str | None = None
        self._last_any_ts: float | None = None
        self._recorded_since_maint = 0

        if db_path is None:
            if readonly:
                raise ValueError("Cannot open an in-memory FlightRecorder in readonly mode")
            self.mode = "memory"
            self.db_path = None
            self._conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
            self._conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
            self._conn.execute("PRAGMA temp_store=MEMORY")
            self._conn.execute("PRAGMA synchronous=OFF")
            self._init_schema()
        elif readonly:
            path = Path(db_path).expanduser()
            if not path.exists() or not path.is_file():
                raise ValueError(f"Flight recorder clip does not exist: {path}")
            self.mode = "clip"
            self.db_path = str(path.resolve())
            self._conn = self._connect_readonly(path.resolve())
            try:
                self._validate_schema()
                self._load_meta()
                self._stats_cache = self._compute_stats()
            except Exception:
                self._conn.close()
                self._closed = True
                raise
        else:
            path = Path(db_path).expanduser()
            path.parent.mkdir(parents=True, exist_ok=True)
            self.mode = "wal"
            self.db_path = str(path.resolve())
            self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
            try:
                self._conn.execute("PRAGMA busy_timeout=2000")
                try:
                    has_tables = bool(
                        self._conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1"
                        ).fetchone()
                    )
                except sqlite3.DatabaseError as exc:
                    raise ValueError(f"Invalid or corrupted flight recorder database: {exc}") from exc
                # Validate existing databases BEFORE switching to WAL so unrelated SQLite files are never mutated.
                if has_tables:
                    self._validate_schema()
                else:
                    self._conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
                self._conn.execute("PRAGMA journal_mode=WAL")
                self._conn.execute("PRAGMA synchronous=NORMAL")
                self._conn.execute("PRAGMA temp_store=MEMORY")
                self._init_schema()
                if has_tables:
                    self._restore_live_state()
            except Exception:
                self._conn.close()
                self._closed = True
                raise

    @classmethod
    def open_readonly(cls, db_path) -> "FlightRecorder":
        return cls(db_path, readonly=True)

    def __enter__(self) -> "FlightRecorder":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            try:
                if self.mode == "wal":
                    try:
                        self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                    except sqlite3.OperationalError:
                        try:
                            self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                        except sqlite3.OperationalError:
                            pass
            finally:
                self._conn.close()

    @contextmanager
    def _tx(self):
        self._conn.execute("BEGIN")
        try:
            yield
        except BaseException:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            raise
        else:
            if self._conn.in_transaction:
                self._conn.execute("COMMIT")

    @staticmethod
    def _connect_readonly(resolved_path: Path) -> sqlite3.Connection:
        uri_base = resolved_path.as_uri()
        for suffix in ("?mode=ro", "?mode=ro&immutable=1"):
            conn = None
            try:
                conn = sqlite3.connect(
                    uri_base + suffix,
                    uri=True,
                    check_same_thread=False,
                    isolation_level=None,
                )
                conn.execute("PRAGMA query_only=ON")
                conn.execute("PRAGMA temp_store=MEMORY")
                conn.execute("PRAGMA busy_timeout=2000")
                conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
                return conn
            except sqlite3.Error as exc:
                if conn is not None:
                    conn.close()
                last_exc = exc
        raise ValueError(f"Could not open flight recorder clip {resolved_path}: {last_exc}")

    def _validate_schema(self) -> None:
        try:
            tables = {
                row[0]
                for row in self._conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            missing = _REQUIRED_TABLES - tables
            if missing:
                raise ValueError(f"Missing flight recorder tables: {', '.join(sorted(missing))}")
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            version = row[0] if row else None
            if version != SCHEMA_VERSION:
                raise ValueError(
                    f"Unsupported flight recorder schema_version: {version!r} (expected {SCHEMA_VERSION!r})"
                )
        except sqlite3.DatabaseError as exc:
            raise ValueError(f"Invalid or corrupted flight recorder database: {exc}") from exc

    def _init_schema(self) -> None:
        with self._tx():
            for statement in _SCHEMA_SQL.strip().split(";"):
                stmt = statement.strip()
                if stmt:
                    self._conn.execute(stmt)
        self._load_meta()
        defaults = {
            "schema_version": SCHEMA_VERSION,
            "host": self._meta.get("host") or socket.gethostname(),
            "logical_cores": self._meta.get("logical_cores") or str(os.cpu_count() or 1),
            "created_utc": self._meta.get("created_utc")
            or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "mode": self.mode,
        }
        to_write = [(k, v) for k, v in defaults.items() if self._meta.get(k) != v]
        if to_write:
            with self._tx():
                self._conn.executemany(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", to_write
                )
            for k, v in to_write:
                self._meta[k] = v

    def _load_meta(self) -> None:
        rows = self._conn.execute("SELECT key, value FROM meta").fetchall()
        self._meta = {k: v for k, v in rows}

    def _restore_live_state(self) -> None:
        """Reload proc_meta cache and latest frame state when reopening a WAL DB."""
        rows = self._conn.execute(
            "SELECT proc_id, pid, created_key, name, exe, cmdline, stack, description, last_ts "
            "FROM proc_meta"
        ).fetchall()
        self._proc_cache.clear()
        id_to_key = {}
        for proc_id, pid, created_key, name, exe, cmdline, stack, desc, last_ts in rows:
            key = (int(pid), float(created_key))
            stack_str = stack or ""
            desc_str = desc or ""
            self._proc_cache[key] = [
                proc_id,
                name,
                exe,
                cmdline,
                stack_str,
                desc_str,
                float(last_ts),
                _raw_desc_sig(desc_str),
                _raw_stack_sig(tuple(s for s in stack_str.split(",") if s)),
            ]
            id_to_key[proc_id] = key

        latest = self._conn.execute(
            "SELECT ts, tab FROM frames ORDER BY frame_id DESC LIMIT 1"
        ).fetchone()
        if latest:
            self._last_any_ts = float(latest[0])
            self._last_tab = latest[1]

        sensor_cols_sql = ", ".join(_SENSOR_KEYS)
        for tab in ("cpu", "gpu"):
            last_row = self._conn.execute(
                f"SELECT frame_id, {sensor_cols_sql} FROM frames "
                "WHERE tab = ? ORDER BY frame_id DESC LIMIT 1",
                (tab,),
            ).fetchone()
            if not last_row:
                continue
            fid = int(last_row[0])
            self._prev_sensors[tab] = dict(zip(_SENSOR_KEYS, last_row[1:]))
            active_raw, _exited, _spawned = self._reconstruct_active_raw(fid, tab)
            self._prev_tracked[tab] = active_raw
            tracked_keys = {}
            for proc_id in active_raw:
                key = id_to_key.get(proc_id)
                if key is not None:
                    tracked_keys[proc_id] = key
            self._prev_tracked_keys[tab] = tracked_keys
            # Leave _prev_live_keys empty until the first live tick so non-top-80 pre-restart processes
            # are not misclassified as newly spawned.
            self._force_keyframe_tabs.add(tab)

    def _logical_cores(self) -> int:
        raw = self._meta.get("logical_cores")
        val = _int(raw)
        return val if val and val > 0 else (os.cpu_count() or 8)

    def _db_bytes(self) -> int:
        page_count = self._conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = self._conn.execute("PRAGMA page_size").fetchone()[0]
        return int(page_count) * int(page_size)

    def _resolve_proc_id_lazy(
        self,
        key: tuple[int, float],
        raw_row: dict,
        pid: int,
        created: float | None,
        ts: float,
        meta_updates: list,
        ts_updates: list,
    ) -> int:
        """Resolve proc_id with zero regex/string formatting on steady-state cache hits."""
        cached = self._proc_cache.get(key)
        if cached is not None and not _needs_meta_enrichment(raw_row, cached):
            proc_id = cached[0]
            if ts > cached[6]:
                cached[6] = ts
                ts_updates.append((ts, proc_id))
            return proc_id

        meta_fields = _extract_proc_meta(raw_row, pid, created, key[1])
        if cached is None:
            cur = self._conn.execute(
                "INSERT INTO proc_meta "
                "(pid, created_key, created, name, exe, cmdline, stack, description, first_ts, last_ts) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    meta_fields["pid"],
                    meta_fields["created_key"],
                    meta_fields["created"],
                    meta_fields["name"],
                    meta_fields["exe"],
                    meta_fields["cmdline"],
                    meta_fields["stack"],
                    meta_fields["description"],
                    ts,
                    ts,
                ),
            )
            proc_id = int(cur.lastrowid)
            self._proc_cache[key] = [
                proc_id,
                meta_fields["name"],
                meta_fields["exe"],
                meta_fields["cmdline"],
                meta_fields["stack"],
                meta_fields["description"],
                ts,
                meta_fields["raw_desc_sig"],
                meta_fields["raw_stack_sig"],
            ]
            return proc_id

        proc_id = cached[0]
        new_name = cached[1]
        new_exe = cached[2]
        new_cmd = cached[3]
        new_stack = cached[4]
        new_desc = cached[5]
        enriched = False

        if meta_fields["name"] and (
            not new_name or new_name.startswith("pid ") or new_name.startswith("(exited ")
        ):
            if meta_fields["name"] != new_name:
                new_name = meta_fields["name"]
                enriched = True
        if meta_fields["exe"] and not new_exe:
            new_exe = meta_fields["exe"]
            enriched = True
        if meta_fields["cmdline"] and not new_cmd:
            new_cmd = meta_fields["cmdline"]
            enriched = True
        if meta_fields["stack"] and (not new_stack or len(meta_fields["stack"]) > len(new_stack)):
            if meta_fields["stack"] != new_stack:
                new_stack = meta_fields["stack"]
                enriched = True
        if meta_fields["description"] and (
            not new_desc
            or new_desc == new_name
            or (new_exe and new_desc == new_exe)
            or len(meta_fields["description"]) > len(new_desc)
        ):
            if meta_fields["description"] != new_desc:
                new_desc = meta_fields["description"]
                enriched = True

        # Always advance raw signatures so we do not re-run regex redaction on unchanged inputs.
        cached[7] = meta_fields["raw_desc_sig"]
        cached[8] = meta_fields["raw_stack_sig"]

        if enriched:
            cached[1] = new_name
            cached[2] = new_exe
            cached[3] = new_cmd
            cached[4] = new_stack
            cached[5] = new_desc
            cached[6] = ts
            meta_updates.append((new_name, new_exe, new_cmd, new_stack, new_desc, ts, proc_id))
        elif ts > cached[6]:
            cached[6] = ts
            ts_updates.append((ts, proc_id))
        return proc_id

    def record(self, packet: dict) -> int | None:
        """Record a detached live CPU or GPU packet and return its frame_id."""
        with self._lock:
            if self._closed or self.mode == "clip":
                return None
            if not isinstance(packet, dict):
                return None
            if packet.get("fatal") or packet.get("error"):
                return None
            tab = packet.get("tab")
            if tab not in ("cpu", "gpu"):
                return None

            ts = _num(packet.get("timestamp"))
            if ts is None:
                ts = time.time()
            mono_ns = _int(packet.get("mono_ns"))
            if mono_ns is None:
                mono_ns = time.perf_counter_ns()

            interval = _num(packet.get("interval"))
            if interval is None or interval <= 0:
                interval = 1.0
            gap_before = None
            if self._last_any_ts is not None:
                dt = ts - self._last_any_ts
                if dt > max(3.5, interval * 2.5):
                    gap_before = round(dt, 2)

            sensors, lps_json, meta_updates_dict = _extract_sensors(packet, tab)

            logical_cores = _int(meta_updates_dict.get("logical_cores")) or self._logical_cores()
            prev_sensors = self._prev_sensors.get(tab)
            spike_score, spike_tags = _compute_spike(sensors, prev_sensors, logical_cores)

            is_first_tab = tab not in self._prev_tracked
            switched_tab = self._last_tab is not None and self._last_tab != tab
            forced_kf = tab in self._force_keyframe_tabs
            since_kf = self._tab_since_keyframe.get(tab, 0)
            is_keyframe = 1 if (is_first_tab or switched_tab or forced_kf or since_kf >= KEYFRAME_INTERVAL) else 0

            # Lightweight numeric/identity pass only (zero regex redaction on the 650-row hot path).
            parsed_rows: dict[tuple[int, float], tuple[dict, int, float | None, tuple]] = {}
            for raw_row in packet.get("rows") or ():
                if not isinstance(raw_row, dict):
                    continue
                extracted = _extract_proc_sample(raw_row, tab)
                if extracted is None:
                    continue
                key, pid, created, sample = extracted
                existing = parsed_rows.get(key)
                if existing is None or _sample_rank(sample) > _sample_rank(existing[3]):
                    parsed_rows[key] = (raw_row, pid, created, sample)

            prev_live_keys = self._prev_live_keys.get(tab)
            prev_tracked = self._prev_tracked.get(tab, {})
            prev_tracked_keys = self._prev_tracked_keys.get(tab, {})
            curr_live_keys = set(parsed_rows.keys())

            # Identify genuinely exited OS processes (absent from ALL live processes, not top-80 eviction).
            exited_items = []
            for proc_id, old_key in prev_tracked_keys.items():
                if old_key not in curr_live_keys:
                    exited_items.append((proc_id, prev_tracked[proc_id]))

            meta_updates = []
            ts_updates = []
            samples_to_insert = []
            new_tracked: dict[int, tuple] = {}
            new_tracked_keys: dict[int, tuple[int, float]] = {}

            with self._tx():
                changed_meta = [
                    (k, v) for k, v in meta_updates_dict.items() if v and self._meta.get(k) != v
                ]
                if changed_meta:
                    self._conn.executemany(
                        "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", changed_meta
                    )
                    for k, v in changed_meta:
                        self._meta[k] = v

                frame_values = (
                    ts,
                    mono_ns,
                    tab,
                    is_keyframe,
                    *(sensors[k] for k in _SENSOR_KEYS),
                    gap_before,
                    lps_json,
                    spike_score,
                    spike_tags,
                )
                cur = self._conn.execute(_FRAME_INSERT_SQL, frame_values)
                frame_id = int(cur.lastrowid)

                if is_keyframe:
                    # Rank all current processes; always keep newly spawned processes, cap at MAX_KEYFRAME_PROCS.
                    scored = []
                    for key, (raw_row, pid, created, sample) in parsed_rows.items():
                        is_spawned = prev_live_keys is not None and key not in prev_live_keys
                        scored.append((1 if is_spawned else 0, _sample_rank(sample), key, raw_row, pid, created, sample))
                    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
                    selected = scored[:MAX_KEYFRAME_PROCS]
                    for is_spawned_flag, _rank, key, raw_row, pid, created, sample in selected:
                        proc_id = self._resolve_proc_id_lazy(
                            key, raw_row, pid, created, ts, meta_updates, ts_updates
                        )
                        flags = STATE_SPAWNED if is_spawned_flag else 0
                        samples_to_insert.append((frame_id, proc_id, *sample, flags))
                        new_tracked[proc_id] = sample
                        new_tracked_keys[proc_id] = key
                else:
                    # Carry forward unchanged tracked processes in memory; write only delta/active/spawned rows.
                    for proc_id, old_sample in prev_tracked.items():
                        old_key = prev_tracked_keys.get(proc_id)
                        if old_key is not None and old_key in curr_live_keys:
                            new_tracked[proc_id] = old_sample
                            new_tracked_keys[proc_id] = old_key

                    key_to_prev_id = {
                        old_key: proc_id for proc_id, old_key in prev_tracked_keys.items()
                    }
                    for key, (raw_row, pid, created, sample) in parsed_rows.items():
                        is_spawned = prev_live_keys is not None and key not in prev_live_keys
                        prev_id = key_to_prev_id.get(key)
                        prev_sample = prev_tracked.get(prev_id) if prev_id is not None else None
                        include = (
                            is_spawned
                            or _sample_is_active(sample)
                            or (prev_sample is not None and _sample_materially_changed(prev_sample, sample))
                        )
                        if not include:
                            if prev_id is not None:
                                cached_pm = self._proc_cache.get(key)
                                if cached_pm is not None and _needs_meta_enrichment(raw_row, cached_pm):
                                    self._resolve_proc_id_lazy(
                                        key, raw_row, pid, created, ts, meta_updates, ts_updates
                                    )
                            continue
                        proc_id = self._resolve_proc_id_lazy(
                            key, raw_row, pid, created, ts, meta_updates, ts_updates
                        )
                        flags = STATE_SPAWNED if is_spawned else 0
                        samples_to_insert.append((frame_id, proc_id, *sample, flags))
                        new_tracked[proc_id] = sample
                        new_tracked_keys[proc_id] = key

                for proc_id, last_sample in exited_items:
                    samples_to_insert.append((frame_id, proc_id, *last_sample, STATE_EXITED))
                    ts_updates.append((ts, proc_id))

                if meta_updates:
                    self._conn.executemany(
                        "UPDATE proc_meta SET name=?, exe=?, cmdline=?, stack=?, description=?, last_ts=? "
                        "WHERE proc_id=?",
                        meta_updates,
                    )
                if ts_updates:
                    self._conn.executemany(
                        "UPDATE proc_meta SET last_ts=? WHERE proc_id=?",
                        ts_updates,
                    )
                if samples_to_insert:
                    self._conn.executemany(_PROC_SAMPLE_INSERT_SQL, samples_to_insert)

            self._prev_sensors[tab] = sensors
            self._prev_tracked[tab] = new_tracked
            self._prev_tracked_keys[tab] = new_tracked_keys
            self._prev_live_keys[tab] = curr_live_keys
            self._force_keyframe_tabs.discard(tab)
            self._tab_since_keyframe[tab] = 1 if is_keyframe else (since_kf + 1)
            self._last_tab = tab
            self._last_any_ts = ts
            self._stats_cache = None
            self._recorded_since_maint += 1

            if self._recorded_since_maint >= MAINTENANCE_INTERVAL:
                self._recorded_since_maint = 0
                self.maintenance(now_ts=ts)

            return frame_id

    def _reconstruct_active_raw(
        self, target_frame_id: int, tab: str
    ) -> tuple[dict[int, tuple], list[tuple[int, tuple]], set[int]]:
        """Replay keyframe + deltas up to target_frame_id, returning (active_map, exited_list, spawned_ids)."""
        kf_row = self._conn.execute(
            "SELECT frame_id FROM frames "
            "WHERE tab = ? AND is_keyframe = 1 AND frame_id <= ? "
            "ORDER BY frame_id DESC LIMIT 1",
            (tab, target_frame_id),
        ).fetchone()
        if kf_row is not None:
            start_fid = int(kf_row[0])
        else:
            first_row = self._conn.execute(
                "SELECT MIN(frame_id) FROM frames WHERE tab = ? AND frame_id <= ?",
                (tab, target_frame_id),
            ).fetchone()
            if not first_row or first_row[0] is None:
                return {}, [], set()
            start_fid = int(first_row[0])

        cols_sql = ", ".join(f"ps.{c}" for c in _PROC_SAMPLE_COLS)
        rows = self._conn.execute(
            f"SELECT ps.frame_id, ps.proc_id, {cols_sql}, ps.state_flags "
            "FROM proc_samples ps "
            "JOIN frames f ON f.frame_id = ps.frame_id "
            "WHERE f.tab = ? AND ps.frame_id >= ? AND ps.frame_id <= ? "
            "ORDER BY ps.frame_id ASC",
            (tab, start_fid, target_frame_id),
        ).fetchall()

        active: dict[int, tuple] = {}
        exited: list[tuple[int, tuple]] = []
        spawned_on_target: set[int] = set()
        for row in rows:
            fid = int(row[0])
            proc_id = int(row[1])
            sample = row[2:-1]
            flags = int(row[-1])
            if flags & STATE_EXITED:
                active.pop(proc_id, None)
                if fid == target_frame_id:
                    exited.append((proc_id, sample))
            else:
                active[proc_id] = sample
                if fid == target_frame_id and (flags & STATE_SPAWNED):
                    spawned_on_target.add(proc_id)
        return active, exited, spawned_on_target

    def _promote_frame_to_keyframe(self, frame_id: int, tab: str) -> None:
        """Materialize full active process state onto frame_id so older frames can be deleted safely."""
        active, _exited, spawned_ids = self._reconstruct_active_raw(frame_id, tab)
        rows = [
            (frame_id, proc_id, *sample, STATE_SPAWNED if proc_id in spawned_ids else 0)
            for proc_id, sample in active.items()
        ]
        if rows:
            self._conn.executemany(_PROC_SAMPLE_INSERT_SQL, rows)
        self._conn.execute("UPDATE frames SET is_keyframe = 1 WHERE frame_id = ?", (frame_id,))

    def _rollup_frames(self, frame_rows: list, bucket_sec: int, rollup_cutoff: float) -> None:
        """Aggregate expired 1s frames into 10s rollups and top-25 rollup_procs."""
        if not frame_rows or self.rollup_seconds <= 0:
            return

        # Group expired frames by (bucket_ts, tab), ignoring ones already past rollup_cutoff.
        buckets: dict[tuple[int, str], list] = {}
        frame_to_bucket: dict[int, tuple[int, str]] = {}
        for row in frame_rows:
            fid = int(row[0])
            ts = float(row[1])
            tab = row[2]
            bucket_ts = int(math.floor(ts / bucket_sec)) * bucket_sec
            if bucket_ts < rollup_cutoff:
                continue
            bkey = (bucket_ts, tab)
            buckets.setdefault(bkey, []).append(row)
            frame_to_bucket[fid] = bkey

        if not buckets:
            return

        # Read existing rollups for buckets that might already exist (incremental merge).
        existing_rollups = {}
        for bucket_ts, tab in buckets:
            er = self._conn.execute(
                "SELECT sample_count, cpu_util_avg, cpu_util_max, cpu_busy_avg, cpu_busy_max, "
                "cpu_mhz_avg, ready_q_max, ram_used_max, ram_total, commit_used_max, commit_limit, "
                "page_reads_max, disk_read_max, disk_write_max, disk_lat_max, net_rx_max, net_tx_max, "
                "gpu_util_max, gpu_mem_max, gpu_mem_total, gpu_temp_max, gpu_power_max, "
                "spike_score, spike_tags "
                "FROM rollups WHERE bucket_ts = ? AND tab = ?",
                (bucket_ts, tab),
            ).fetchone()
            if er is not None:
                existing_rollups[(bucket_ts, tab)] = er

        def _max_opt(*vals):
            clean = [v for v in vals if v is not None]
            return max(clean) if clean else None

        def _avg_merge(prev_avg, prev_n, new_vals):
            clean = [v for v in new_vals if v is not None]
            if prev_avg is not None and prev_n > 0:
                if clean:
                    return (prev_avg * prev_n + sum(clean)) / (prev_n + len(clean))
                return prev_avg
            return (sum(clean) / len(clean)) if clean else None

        rollup_rows = []
        for (bucket_ts, tab), rows in buckets.items():
            er = existing_rollups.get((bucket_ts, tab))
            prev_n = int(er[0]) if er else 0
            count = prev_n + len(rows)

            # Column indices in frame_rows:
            # 0:frame_id 1:ts 2:tab 3:cpu_util 4:cpu_busy 5:cpu_mhz 6:ready_q
            # 7:ram_used 8:ram_total 9:commit_used 10:commit_limit 11:page_reads_s
            # 12:disk_read_bps 13:disk_write_bps 14:disk_lat_ms 15:net_rx_bps 16:net_tx_bps
            # 17:gpu_util 18:gpu_mem_used 19:gpu_mem_total 20:gpu_temp 21:gpu_power
            # 22:spike_score 23:spike_tags
            cpu_utils = [r[3] for r in rows]
            cpu_busys = [r[4] for r in rows]
            cpu_mhzs = [r[5] for r in rows]

            rollup_rows.append((
                bucket_ts,
                tab,
                count,
                _avg_merge(er[1] if er else None, prev_n, cpu_utils),
                _max_opt(er[2] if er else None, *cpu_utils),
                _avg_merge(er[3] if er else None, prev_n, cpu_busys),
                _max_opt(er[4] if er else None, *cpu_busys),
                _avg_merge(er[5] if er else None, prev_n, cpu_mhzs),
                _max_opt(er[6] if er else None, *(r[6] for r in rows)),
                _max_opt(er[7] if er else None, *(r[7] for r in rows)),
                _max_opt(er[8] if er else None, *(r[8] for r in rows)),
                _max_opt(er[9] if er else None, *(r[9] for r in rows)),
                _max_opt(er[10] if er else None, *(r[10] for r in rows)),
                _max_opt(er[11] if er else None, *(r[11] for r in rows)),
                _max_opt(er[12] if er else None, *(r[12] for r in rows)),
                _max_opt(er[13] if er else None, *(r[13] for r in rows)),
                _max_opt(er[14] if er else None, *(r[14] for r in rows)),
                _max_opt(er[15] if er else None, *(r[15] for r in rows)),
                _max_opt(er[16] if er else None, *(r[16] for r in rows)),
                _max_opt(er[17] if er else None, *(r[17] for r in rows)),
                _max_opt(er[18] if er else None, *(r[18] for r in rows)),
                _max_opt(er[19] if er else None, *(r[19] for r in rows)),
                _max_opt(er[20] if er else None, *(r[20] for r in rows)),
                _max_opt(er[21] if er else None, *(r[21] for r in rows)),
                max([er[22] if er else 0.0, *(float(r[22] or 0.0) for r in rows)]),
                _merge_tags([er[23] if er else "", *(r[23] for r in rows)]),
            ))

        self._conn.executemany(
            "INSERT OR REPLACE INTO rollups ("
            "bucket_ts, tab, sample_count, cpu_util_avg, cpu_util_max, cpu_busy_avg, cpu_busy_max, "
            "cpu_mhz_avg, ready_q_max, ram_used_max, ram_total, commit_used_max, commit_limit, "
            "page_reads_max, disk_read_max, disk_write_max, disk_lat_max, net_rx_max, net_tx_max, "
            "gpu_util_max, gpu_mem_max, gpu_mem_total, gpu_temp_max, gpu_power_max, "
            "spike_score, spike_tags"
            ") VALUES (" + ", ".join("?" for _ in range(26)) + ")",
            rollup_rows,
        )

        # Aggregate proc_samples into rollup_procs (top MAX_ROLLUP_PROCS per bucket/tab),
        # carrying forward live baseline processes across quiet delta-only buckets.
        bucket_procs: dict[tuple[int, str], dict[int, list]] = {bkey: {} for bkey in buckets}
        for bucket_ts, tab in buckets:
            existing_rp = self._conn.execute(
                "SELECT proc_id, cpu_max, mem_max, vram_max, io_max, handles_max, threads_max, gpu_max "
                "FROM rollup_procs WHERE bucket_ts = ? AND tab = ?",
                (bucket_ts, tab),
            ).fetchall()
            target_map = bucket_procs[(bucket_ts, tab)]
            for proc_id, cpu_m, mem_m, vram_m, io_m, hnd_m, thr_m, gpu_m in existing_rp:
                target_map[int(proc_id)] = [cpu_m, mem_m, vram_m, io_m, hnd_m, thr_m, gpu_m]

        def _accum(target_map: dict[int, list], proc_id: int, vals: tuple) -> None:
            acc = target_map.get(proc_id)
            if acc is None:
                target_map[proc_id] = list(vals)
            else:
                for i, v in enumerate(vals):
                    if v is not None and (acc[i] is None or v > acc[i]):
                        acc[i] = v

        def _sample_to_rollup_vals(sample: tuple) -> tuple:
            # _PROC_SAMPLE_COLS indices: 0:cpu 2:mem 3:ws 5:threads 6:handles 7:io_bps 11:vram_local 12:vram_ded 14:gpu_pct
            mem_val = sample[2] if sample[2] is not None else sample[3]
            vram_val = sample[11] if sample[11] is not None else sample[12]
            return (sample[0], mem_val, vram_val, sample[7], sample[6], sample[5], sample[14])

        all_exp_fids = [int(r[0]) for r in frame_rows]
        samples_by_fid: dict[int, list] = {}
        for offset in range(0, len(all_exp_fids), 400):
            chunk = all_exp_fids[offset : offset + 400]
            placeholders = ",".join("?" for _ in chunk)
            p_rows = self._conn.execute(
                f"SELECT frame_id, proc_id, cpu, mem, ws, vram_local, vram_ded, "
                f"io_bps, handles, threads, gpu_pct, state_flags "
                f"FROM proc_samples WHERE frame_id IN ({placeholders})",
                chunk,
            ).fetchall()
            for fid, proc_id, cpu, mem, ws, vloc, vded, io_bps, handles, threads, gpu_pct, flags in p_rows:
                mem_val = mem if mem is not None else ws
                vram_val = vloc if vloc is not None else vded
                vals = (cpu, mem_val, vram_val, io_bps, handles, threads, gpu_pct)
                samples_by_fid.setdefault(int(fid), []).append((int(proc_id), vals, int(flags)))

        frames_by_tab: dict[str, list] = {}
        for row in frame_rows:
            frames_by_tab.setdefault(row[2], []).append((int(row[0]), int(row[24])))

        for tab, tab_frame_items in frames_by_tab.items():
            first_fid, first_is_kf = tab_frame_items[0]
            running_active: dict[int, tuple] = {}
            if first_is_kf == 0:
                prev_row = self._conn.execute(
                    "SELECT frame_id FROM frames WHERE tab = ? AND frame_id < ? "
                    "ORDER BY frame_id DESC LIMIT 1",
                    (tab, first_fid),
                ).fetchone()
                if prev_row is not None:
                    prev_active, _ex, _sp = self._reconstruct_active_raw(int(prev_row[0]), tab)
                    for pid_id, sample in prev_active.items():
                        running_active[pid_id] = _sample_to_rollup_vals(sample)

            seeded_buckets: set[tuple[int, str]] = set()
            for fid, is_kf in tab_frame_items:
                if is_kf:
                    running_active.clear()
                bkey = frame_to_bucket.get(fid)
                if bkey is not None and bkey not in seeded_buckets:
                    target_map = bucket_procs[bkey]
                    for pid_id, vals in running_active.items():
                        _accum(target_map, pid_id, vals)
                    seeded_buckets.add(bkey)
                for proc_id, vals, flags in samples_by_fid.get(fid, ()):
                    if flags & STATE_EXITED:
                        if bkey is not None:
                            _accum(bucket_procs[bkey], proc_id, vals)
                        running_active.pop(proc_id, None)
                    else:
                        running_active[proc_id] = vals
                        if bkey is not None:
                            _accum(bucket_procs[bkey], proc_id, vals)

        rp_insert = []
        for (bucket_ts, tab), proc_map in bucket_procs.items():
            self._conn.execute(
                "DELETE FROM rollup_procs WHERE bucket_ts = ? AND tab = ?",
                (bucket_ts, tab),
            )
            ranked = sorted(
                proc_map.items(),
                key=lambda kv: _rollup_proc_rank(tuple(kv[1])),
                reverse=True,
            )[:MAX_ROLLUP_PROCS]
            for proc_id, acc in ranked:
                rp_insert.append((bucket_ts, tab, proc_id, *acc))

        if rp_insert:
            self._conn.executemany(
                "INSERT OR REPLACE INTO rollup_procs "
                "(bucket_ts, tab, proc_id, cpu_max, mem_max, vram_max, io_max, handles_max, threads_max, gpu_max) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                rp_insert,
            )

    def _delete_frames_before(self, frame_ids: list[int]) -> None:
        if not frame_ids:
            return
        for offset in range(0, len(frame_ids), 400):
            chunk = frame_ids[offset : offset + 400]
            placeholders = ",".join("?" for _ in chunk)
            self._conn.execute(f"DELETE FROM proc_samples WHERE frame_id IN ({placeholders})", chunk)
            self._conn.execute(f"DELETE FROM frames WHERE frame_id IN ({placeholders})", chunk)

    def _prune_orphan_proc_meta(self) -> None:
        orphan_rows = self._conn.execute(
            "SELECT proc_id, pid, created_key FROM proc_meta "
            "WHERE proc_id NOT IN (SELECT DISTINCT proc_id FROM proc_samples) "
            "AND proc_id NOT IN (SELECT DISTINCT proc_id FROM rollup_procs)"
        ).fetchall()
        if not orphan_rows:
            return
        orphan_ids = [int(r[0]) for r in orphan_rows]
        for offset in range(0, len(orphan_ids), 400):
            chunk = orphan_ids[offset : offset + 400]
            placeholders = ",".join("?" for _ in chunk)
            self._conn.execute(f"DELETE FROM proc_meta WHERE proc_id IN ({placeholders})", chunk)
        for _proc_id, pid, created_key in orphan_rows:
            self._proc_cache.pop((int(pid), float(created_key)), None)

    def _reclaim_space(self, force_vacuum: bool = False) -> None:
        try:
            self._conn.execute("PRAGMA incremental_vacuum")
        except sqlite3.OperationalError:
            pass
        if force_vacuum and self._db_bytes() > self.max_db_bytes:
            try:
                self._conn.execute("VACUUM")
            except sqlite3.OperationalError:
                pass

    def maintenance(self, now_ts: float | None = None) -> None:
        """Compact expired 1s frames into 10s rollups, prune expired data, and enforce max_db_bytes."""
        with self._lock:
            if self._closed or self.mode == "clip":
                return

            if now_ts is None:
                f_max = self._conn.execute("SELECT MAX(ts) FROM frames").fetchone()[0]
                r_max = self._conn.execute("SELECT MAX(bucket_ts) FROM rollups").fetchone()[0]
                candidates = [v for v in (f_max, r_max) if v is not None]
                now_ts = float(max(candidates)) if candidates else time.time()
            else:
                now_ts = float(now_ts)

            hr_cutoff = now_ts - self.high_res_seconds
            rollup_cutoff = now_ts - self.rollup_seconds

            did_delete = False
            with self._tx():
                expired_frames = self._conn.execute(
                    "SELECT frame_id, ts, tab, cpu_util, cpu_busy, cpu_mhz, ready_q, "
                    "ram_used, ram_total, commit_used, commit_limit, page_reads_s, "
                    "disk_read_bps, disk_write_bps, disk_lat_ms, net_rx_bps, net_tx_bps, "
                    "gpu_util, gpu_mem_used, gpu_mem_total, gpu_temp, gpu_power, "
                    "spike_score, spike_tags, is_keyframe "
                    "FROM frames WHERE ts < ? ORDER BY frame_id ASC",
                    (hr_cutoff,),
                ).fetchall()

                if expired_frames:
                    # Promote the first surviving frame per tab to a full keyframe before deleting older frames.
                    expired_tabs = {r[2] for r in expired_frames}
                    for tab in expired_tabs:
                        first_survivor = self._conn.execute(
                            "SELECT frame_id, is_keyframe FROM frames "
                            "WHERE tab = ? AND ts >= ? ORDER BY frame_id ASC LIMIT 1",
                            (tab, hr_cutoff),
                        ).fetchone()
                        if first_survivor and int(first_survivor[1]) == 0:
                            self._promote_frame_to_keyframe(int(first_survivor[0]), tab)

                    self._rollup_frames(expired_frames, self.rollup_bucket_seconds, rollup_cutoff)
                    self._delete_frames_before([int(r[0]) for r in expired_frames])
                    did_delete = True

                # Prune expired rollups.
                old_rollups = self._conn.execute(
                    "SELECT COUNT(*) FROM rollups WHERE bucket_ts < ?",
                    (rollup_cutoff,),
                ).fetchone()[0]
                if old_rollups:
                    self._conn.execute("DELETE FROM rollup_procs WHERE bucket_ts < ?", (rollup_cutoff,))
                    self._conn.execute("DELETE FROM rollups WHERE bucket_ts < ?", (rollup_cutoff,))
                    did_delete = True

                if did_delete:
                    self._prune_orphan_proc_meta()

            if did_delete:
                self._reclaim_space(force_vacuum=False)

            # Enforce hard max_db_bytes ceiling by trimming oldest rollups first, then oldest frames.
            for _ in range(16):
                if self._db_bytes() <= self.max_db_bytes:
                    break
                pruned_any = False
                with self._tx():
                    r_count = self._conn.execute("SELECT COUNT(*) FROM rollups").fetchone()[0]
                    if r_count > 0:
                        drop_n = max(1, r_count // 4)
                        drop_rows = self._conn.execute(
                            "SELECT bucket_ts, tab FROM rollups ORDER BY bucket_ts ASC, tab ASC LIMIT ?",
                            (drop_n,),
                        ).fetchall()
                        for b_ts, tab in drop_rows:
                            self._conn.execute(
                                "DELETE FROM rollup_procs WHERE bucket_ts = ? AND tab = ?",
                                (b_ts, tab),
                            )
                            self._conn.execute(
                                "DELETE FROM rollups WHERE bucket_ts = ? AND tab = ?",
                                (b_ts, tab),
                            )
                        pruned_any = True
                    else:
                        f_count = self._conn.execute("SELECT COUNT(*) FROM frames").fetchone()[0]
                        if f_count <= 1:
                            break
                        drop_n = max(1, min(f_count - 1, f_count // 4))
                        drop_rows = self._conn.execute(
                            "SELECT frame_id, tab FROM frames ORDER BY frame_id ASC LIMIT ?",
                            (drop_n,),
                        ).fetchall()
                        max_drop_fid = int(drop_rows[-1][0])
                        for tab in {r[1] for r in drop_rows}:
                            survivor = self._conn.execute(
                                "SELECT frame_id, is_keyframe FROM frames "
                                "WHERE tab = ? AND frame_id > ? ORDER BY frame_id ASC LIMIT 1",
                                (tab, max_drop_fid),
                            ).fetchone()
                            if survivor and int(survivor[1]) == 0:
                                self._promote_frame_to_keyframe(int(survivor[0]), tab)
                        self._delete_frames_before([int(r[0]) for r in drop_rows])
                        pruned_any = True

                    if pruned_any:
                        self._prune_orphan_proc_meta()

                if not pruned_any:
                    break
                self._reclaim_space(force_vacuum=True)

            # Sync in-memory active state if an entire tab's frames were pruned away.
            for tab in ("cpu", "gpu"):
                rem = self._conn.execute(
                    "SELECT COUNT(*) FROM frames WHERE tab = ?", (tab,)
                ).fetchone()[0]
                if rem == 0:
                    self._prev_tracked.pop(tab, None)
                    self._prev_tracked_keys.pop(tab, None)
                    self._prev_live_keys.pop(tab, None)
                    self._prev_sensors.pop(tab, None)
                    self._tab_since_keyframe.pop(tab, None)

            self._stats_cache = None

    def _compute_stats(self) -> dict:
        f_cnt, f_min, f_max, f_spikes = self._conn.execute(
            "SELECT COUNT(*), MIN(ts), MAX(ts), "
            "COALESCE(SUM(CASE WHEN spike_score >= 1.0 THEN 1 ELSE 0 END), 0) "
            "FROM frames"
        ).fetchone()
        r_cnt, r_min, r_max = self._conn.execute(
            "SELECT COUNT(*), MIN(bucket_ts), MAX(bucket_ts) FROM rollups"
        ).fetchone()
        if f_min is not None:
            r_spikes = self._conn.execute(
                "SELECT COUNT(*) FROM rollups WHERE bucket_ts < ? AND spike_score >= 1.0",
                (f_min,),
            ).fetchone()[0]
        else:
            r_spikes = self._conn.execute(
                "SELECT COUNT(*) FROM rollups WHERE spike_score >= 1.0"
            ).fetchone()[0]
        p_cnt = self._conn.execute("SELECT COUNT(*) FROM proc_meta").fetchone()[0]

        oldest_candidates = [float(v) for v in (f_min, r_min) if v is not None]
        newest_candidates = [float(v) for v in (f_max, r_max) if v is not None]
        oldest_ts = min(oldest_candidates) if oldest_candidates else None
        newest_ts = max(newest_candidates) if newest_candidates else None
        span_seconds = (
            round(max(0.0, newest_ts - oldest_ts), 3)
            if (oldest_ts is not None and newest_ts is not None)
            else 0.0
        )
        high_res_span = (
            round(max(0.0, float(f_max) - float(f_min)), 3)
            if (f_min is not None and f_max is not None)
            else 0.0
        )

        return {
            "frames": int(f_cnt),
            "rollups": int(r_cnt),
            "proc_meta": int(p_cnt),
            "span_seconds": span_seconds,
            "high_res_span": high_res_span,
            "db_bytes": self._db_bytes(),
            "mode": self.mode,
            "db_path": self.db_path,
            "spikes_count": int(f_spikes) + int(r_spikes),
            "oldest_ts": oldest_ts,
            "newest_ts": newest_ts,
            "host": self._meta.get("host"),
            "cpu_brand": self._meta.get("cpu_brand"),
            "gpu_name": self._meta.get("gpu_name"),
        }

    def stats(self) -> dict:
        """Return cached storage, span, and metadata statistics (0 SQL queries on cache hit)."""
        with self._lock:
            if self._closed:
                if self._stats_cache is not None:
                    return dict(self._stats_cache)
                return {
                    "frames": 0,
                    "rollups": 0,
                    "proc_meta": 0,
                    "span_seconds": 0.0,
                    "high_res_span": 0.0,
                    "db_bytes": 0,
                    "mode": self.mode,
                    "db_path": self.db_path,
                    "spikes_count": 0,
                    "oldest_ts": None,
                    "newest_ts": None,
                    "host": self._meta.get("host"),
                    "cpu_brand": self._meta.get("cpu_brand"),
                    "gpu_name": self._meta.get("gpu_name"),
                }
            if self._stats_cache is None:
                self._stats_cache = self._compute_stats()
            return dict(self._stats_cache)

    def timeline(self, tab: str | None = None, *, zoom: str = "all") -> list[dict]:
        """Return chronological timeline entries for high_res (1s) or all (10s + 1s, non-overlapping)."""
        if zoom not in ("all", "high_res"):
            raise ValueError(f"Unsupported zoom mode: {zoom!r}")
        if tab not in (None, "cpu", "gpu"):
            raise ValueError(f"Unsupported tab filter: {tab!r}")

        with self._lock:
            if self._closed:
                return []
            if tab is not None:
                f_rows = self._conn.execute(
                    "SELECT frame_id, ts, tab, cpu_util, cpu_busy, gpu_util, "
                    "ram_used, ram_total, gpu_mem_used, gpu_mem_total, "
                    "disk_lat_ms, ready_q, spike_score, spike_tags, gap_before "
                    "FROM frames WHERE tab = ? ORDER BY ts ASC, frame_id ASC",
                    (tab,),
                ).fetchall()
            else:
                f_rows = self._conn.execute(
                    "SELECT frame_id, ts, tab, cpu_util, cpu_busy, gpu_util, "
                    "ram_used, ram_total, gpu_mem_used, gpu_mem_total, "
                    "disk_lat_ms, ready_q, spike_score, spike_tags, gap_before "
                    "FROM frames ORDER BY ts ASC, frame_id ASC"
                ).fetchall()

            frame_entries = [
                {
                    "id": int(r[0]),
                    "tier": "1s",
                    "ts": float(r[1]),
                    "tab": r[2],
                    "cpu": r[3] if r[3] is not None else r[4],
                    "gpu": r[5],
                    "ram_pct": _pct(r[6], r[7]),
                    "vram_pct": _pct(r[8], r[9]),
                    "disk_lat": r[10],
                    "ready_q": r[11],
                    "spike_score": float(r[12] or 0.0),
                    "spike_tags": _parse_tags(r[13]),
                    "gap_before": r[14],
                }
                for r in f_rows
            ]

            if zoom == "high_res":
                return frame_entries

            earliest_1s_ts = frame_entries[0]["ts"] if frame_entries else None
            r_where = []
            r_params: list = []
            if tab is not None:
                r_where.append("tab = ?")
                r_params.append(tab)
            if earliest_1s_ts is not None:
                r_where.append("bucket_ts < ?")
                r_params.append(earliest_1s_ts)
            where_sql = (" WHERE " + " AND ".join(r_where)) if r_where else ""

            r_rows = self._conn.execute(
                "SELECT bucket_ts, tab, cpu_util_max, cpu_util_avg, cpu_busy_max, cpu_busy_avg, "
                "gpu_util_max, ram_used_max, ram_total, gpu_mem_max, gpu_mem_total, "
                "disk_lat_max, ready_q_max, spike_score, spike_tags "
                f"FROM rollups{where_sql} ORDER BY bucket_ts ASC, tab ASC",
                r_params,
            ).fetchall()

            rollup_entries = []
            for r in r_rows:
                cpu_val = next((v for v in (r[2], r[3], r[4], r[5]) if v is not None), None)
                rollup_entries.append({
                    "id": int(r[0]),
                    "tier": "10s",
                    "ts": float(r[0]),
                    "tab": r[1],
                    "cpu": cpu_val,
                    "gpu": r[6],
                    "ram_pct": _pct(r[7], r[8]),
                    "vram_pct": _pct(r[9], r[10]),
                    "disk_lat": r[11],
                    "ready_q": r[12],
                    "spike_score": float(r[13] or 0.0),
                    "spike_tags": _parse_tags(r[14]),
                    "gap_before": None,
                })

            combined = rollup_entries + frame_entries
            combined.sort(key=lambda entry: entry["ts"])
            return combined

    def find_spikes(
        self,
        tab: str | None = None,
        *,
        zoom: str = "all",
        min_score: float = 1.0,
    ) -> list[int]:
        """Return sorted timeline indices whose spike_score >= min_score."""
        entries = self.timeline(tab=tab, zoom=zoom)
        return [
            idx
            for idx, entry in enumerate(entries)
            if (entry.get("spike_score") or 0.0) >= min_score
        ]

    def exited_between(self, before_id: int, after_id: int, tab: str) -> set[int]:
        """Return all proc_ids that recorded STATE_EXITED in (before_id, after_id] for tab."""
        if tab not in ("cpu", "gpu"):
            raise ValueError(f"Unsupported tab filter: {tab!r}")
        if before_id is None or after_id is None:
            return set()
        b_id = int(before_id)
        a_id = int(after_id)
        if a_id <= b_id:
            return set()
        with self._lock:
            if self._closed:
                return set()
            rows = self._conn.execute(
                "SELECT DISTINCT ps.proc_id "
                "FROM proc_samples ps "
                "JOIN frames f ON f.frame_id = ps.frame_id "
                "WHERE f.tab = ? AND ps.frame_id > ? AND ps.frame_id <= ? "
                "AND (ps.state_flags & ?) != 0",
                (tab, b_id, a_id, STATE_EXITED),
            ).fetchall()
            return {int(r[0]) for r in rows}

    def _fetch_proc_meta_map(self, proc_ids: set[int]) -> dict[int, dict]:
        if not proc_ids:
            return {}
        out: dict[int, dict] = {}
        ids = list(proc_ids)
        for offset in range(0, len(ids), 400):
            chunk = ids[offset : offset + 400]
            placeholders = ",".join("?" for _ in chunk)
            rows = self._conn.execute(
                f"SELECT proc_id, pid, created, name, exe, cmdline, stack, description "
                f"FROM proc_meta WHERE proc_id IN ({placeholders})",
                chunk,
            ).fetchall()
            for proc_id, pid, created, name, exe, cmdline, stack, desc in rows:
                out[int(proc_id)] = {
                    "pid": int(pid),
                    "created": created,
                    "name": name,
                    "exe": exe,
                    "cmdline": cmdline,
                    "stack": stack or "",
                    "description": desc or "",
                }
        return out

    def _public_meta(self) -> dict:
        return {
            "host": self._meta.get("host"),
            "cpu_brand": self._meta.get("cpu_brand"),
            "gpu_name": self._meta.get("gpu_name"),
            "logical_cores": _int(self._meta.get("logical_cores")),
        }

    def get_frame(self, entry_id: int, tier: str = "1s", tab: str | None = None) -> dict | None:
        """Reconstruct a complete frame snapshot for a 1s frame_id or 10s bucket_ts."""
        if tier not in ("1s", "10s"):
            raise ValueError(f"Unsupported tier: {tier!r}")
        if tab not in (None, "cpu", "gpu"):
            raise ValueError(f"Unsupported tab filter: {tab!r}")

        with self._lock:
            if self._closed:
                return None
            if tier == "1s":
                sensor_sql = ", ".join(_SENSOR_KEYS)
                row = self._conn.execute(
                    f"SELECT frame_id, ts, tab, gap_before, lps_json, spike_score, spike_tags, {sensor_sql} "
                    "FROM frames WHERE frame_id = ?",
                    (int(entry_id),),
                ).fetchone()
                if row is None:
                    return None
                frame_tab = row[2]
                if tab is not None and frame_tab != tab:
                    return None

                sensors = dict(zip(_SENSOR_KEYS, row[7:]))
                lps = json.loads(row[4]) if row[4] else None

                active_raw, exited_raw, spawned_ids = self._reconstruct_active_raw(int(row[0]), frame_tab)
                all_ids = set(active_raw.keys()) | {pid for pid, _ in exited_raw}
                meta_map = self._fetch_proc_meta_map(all_ids)

                processes = []
                for proc_id, sample in active_raw.items():
                    pm = meta_map.get(proc_id)
                    if pm is None:
                        continue
                    processes.append(
                        _sample_to_process_dict(
                            proc_id,
                            pm,
                            sample,
                            spawned=(proc_id in spawned_ids),
                            exited=False,
                        )
                    )

                exited = []
                for proc_id, sample in exited_raw:
                    pm = meta_map.get(proc_id)
                    if pm is None:
                        continue
                    exited.append(
                        _sample_to_process_dict(
                            proc_id,
                            pm,
                            sample,
                            spawned=False,
                            exited=True,
                        )
                    )

                if frame_tab == "gpu":
                    processes.sort(
                        key=lambda p: (
                            -(p["vram_local"] or p["vram_ded"] or 0),
                            -(p["gpu"] or 0.0),
                            -(p["vram_shared"] or 0),
                            -(p["cpu"] or 0.0),
                            p["pid"],
                        )
                    )
                else:
                    processes.sort(
                        key=lambda p: (
                            -(p["cpu"] or 0.0),
                            -(p["io"] or 0.0),
                            -(p["mem"] or p["ws"] or 0),
                            p["pid"],
                        )
                    )

                return {
                    "id": int(row[0]),
                    "tier": "1s",
                    "ts": float(row[1]),
                    "tab": frame_tab,
                    "gap_before": row[3],
                    "spike_score": float(row[5] or 0.0),
                    "spike_tags": _parse_tags(row[6]),
                    "sensors": sensors,
                    "lps": lps,
                    "processes": processes,
                    "exited": exited,
                    "meta": self._public_meta(),
                }

            # tier == "10s"
            if tab is not None:
                row = self._conn.execute(
                    "SELECT bucket_ts, tab, cpu_util_avg, cpu_util_max, cpu_busy_avg, cpu_busy_max, "
                    "cpu_mhz_avg, ready_q_max, ram_used_max, ram_total, commit_used_max, commit_limit, "
                    "page_reads_max, disk_read_max, disk_write_max, disk_lat_max, net_rx_max, net_tx_max, "
                    "gpu_util_max, gpu_mem_max, gpu_mem_total, gpu_temp_max, gpu_power_max, "
                    "spike_score, spike_tags "
                    "FROM rollups WHERE bucket_ts = ? AND tab = ?",
                    (int(entry_id), tab),
                ).fetchone()
            else:
                row = self._conn.execute(
                    "SELECT bucket_ts, tab, cpu_util_avg, cpu_util_max, cpu_busy_avg, cpu_busy_max, "
                    "cpu_mhz_avg, ready_q_max, ram_used_max, ram_total, commit_used_max, commit_limit, "
                    "page_reads_max, disk_read_max, disk_write_max, disk_lat_max, net_rx_max, net_tx_max, "
                    "gpu_util_max, gpu_mem_max, gpu_mem_total, gpu_temp_max, gpu_power_max, "
                    "spike_score, spike_tags "
                    "FROM rollups WHERE bucket_ts = ? ORDER BY tab ASC LIMIT 1",
                    (int(entry_id),),
                ).fetchone()
            if row is None:
                return None

            bucket_ts = int(row[0])
            rollup_tab = row[1]
            sensors = dict.fromkeys(_SENSOR_KEYS, None)
            sensors["cpu_util"] = row[3] if row[3] is not None else row[2]
            sensors["cpu_busy"] = row[5] if row[5] is not None else row[4]
            sensors["cpu_mhz"] = row[6]
            sensors["ready_q"] = row[7]
            sensors["ram_used"] = row[8]
            sensors["ram_total"] = row[9]
            sensors["commit_used"] = row[10]
            sensors["commit_limit"] = row[11]
            sensors["page_reads_s"] = row[12]
            sensors["disk_read_bps"] = row[13]
            sensors["disk_write_bps"] = row[14]
            sensors["disk_lat_ms"] = row[15]
            sensors["net_rx_bps"] = row[16]
            sensors["net_tx_bps"] = row[17]
            sensors["gpu_util"] = row[18]
            sensors["gpu_mem_used"] = row[19]
            sensors["gpu_mem_total"] = row[20]
            sensors["gpu_temp"] = row[21]
            sensors["gpu_power"] = row[22]

            rp_rows = self._conn.execute(
                "SELECT proc_id, cpu_max, mem_max, vram_max, io_max, handles_max, threads_max, gpu_max "
                "FROM rollup_procs WHERE bucket_ts = ? AND tab = ?",
                (bucket_ts, rollup_tab),
            ).fetchall()
            meta_map = self._fetch_proc_meta_map({int(r[0]) for r in rp_rows})
            processes = []
            for proc_id, cpu_m, mem_m, vram_m, io_m, hnd_m, thr_m, gpu_m in rp_rows:
                pm = meta_map.get(int(proc_id))
                if pm is None:
                    continue
                sample = (
                    cpu_m,
                    None,
                    mem_m,
                    None,
                    None,
                    thr_m,
                    hnd_m,
                    io_m,
                    None,
                    None,
                    None,
                    vram_m,
                    None,
                    None,
                    gpu_m,
                    None,
                    None,
                    None,
                    None,
                )
                processes.append(
                    _sample_to_process_dict(int(proc_id), pm, sample, spawned=False, exited=False)
                )

            if rollup_tab == "gpu":
                processes.sort(
                    key=lambda p: (-(p["vram_local"] or 0), -(p["gpu"] or 0.0), -(p["cpu"] or 0.0), p["pid"])
                )
            else:
                processes.sort(
                    key=lambda p: (-(p["cpu"] or 0.0), -(p["io"] or 0.0), -(p["mem"] or 0), p["pid"])
                )

            return {
                "id": bucket_ts,
                "tier": "10s",
                "ts": float(bucket_ts),
                "tab": rollup_tab,
                "gap_before": None,
                "spike_score": float(row[23] or 0.0),
                "spike_tags": _parse_tags(row[24]),
                "sensors": sensors,
                "lps": None,
                "processes": processes,
                "exited": [],
                "meta": self._public_meta(),
            }

    def export_clip(self, dest_path, *, since_seconds: float | None = None) -> dict:
        """Export a self-contained SQLite clip atomically without holding self._lock across disk I/O."""
        if since_seconds is not None:
            since_val = _num(since_seconds)
            if since_val is None or since_val < 0:
                raise ValueError("since_seconds must be a finite non-negative number")
            since_seconds = since_val

        dest = Path(dest_path).expanduser()
        dest.parent.mkdir(parents=True, exist_ok=True)
        resolved_dest = dest.resolve()

        with self._lock:
            if self._closed:
                raise RuntimeError("FlightRecorder is closed")
            if self.db_path is not None and Path(self.db_path).resolve() == resolved_dest:
                raise ValueError("Cannot export clip over the currently open database file")

        fd, tmp_name = tempfile.mkstemp(prefix=".clip-", suffix=".sqlite", dir=str(dest.parent))
        os.close(fd)
        tmp_path = Path(tmp_name)

        dest_conn = None
        try:
            if since_seconds is None:
                dest_conn = sqlite3.connect(str(tmp_path), isolation_level=None)
                with self._lock:
                    if self._closed:
                        raise RuntimeError("FlightRecorder is closed")
                    self._conn.backup(dest_conn)
                # Lock released before finalization, journal_mode switch, close, and atomic replace.
                dest_conn.execute("PRAGMA journal_mode=DELETE")
                dest_conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('mode', 'clip')")
            else:
                all_frame_cols = (
                    "frame_id, ts, mono_ns, tab, is_keyframe, "
                    + ", ".join(_SENSOR_KEYS)
                    + ", gap_before, lps_json, spike_score, spike_tags"
                )
                ps_cols = "frame_id, proc_id, " + ", ".join(_PROC_SAMPLE_COLS) + ", state_flags"

                # Read the windowed snapshot under self._lock, then release before all destination disk writes.
                with self._lock:
                    if self._closed:
                        raise RuntimeError("FlightRecorder is closed")
                    meta_rows = self._conn.execute("SELECT key, value FROM meta").fetchall()
                    f_max = self._conn.execute("SELECT MAX(ts) FROM frames").fetchone()[0]
                    r_max = self._conn.execute("SELECT MAX(bucket_ts) FROM rollups").fetchone()[0]
                    newest_candidates = [float(v) for v in (f_max, r_max) if v is not None]

                    frame_rows = []
                    ps_rows_all = []
                    kf_promote_fids = []
                    kf_rows_all = []
                    rollup_rows = []
                    rp_rows = []
                    pm_rows_all = []

                    if newest_candidates:
                        newest_ts = max(newest_candidates)
                        cutoff = newest_ts - since_seconds
                        frame_rows = self._conn.execute(
                            f"SELECT {all_frame_cols} FROM frames WHERE ts >= ? ORDER BY frame_id ASC",
                            (cutoff,),
                        ).fetchall()

                        copied_fids = [int(r[0]) for r in frame_rows]
                        referenced_proc_ids: set[int] = set()

                        for offset in range(0, len(copied_fids), 400):
                            chunk = copied_fids[offset : offset + 400]
                            in_ph = ",".join("?" for _ in chunk)
                            ps_chunk = self._conn.execute(
                                f"SELECT {ps_cols} FROM proc_samples WHERE frame_id IN ({in_ph})",
                                chunk,
                            ).fetchall()
                            if ps_chunk:
                                ps_rows_all.extend(ps_chunk)
                                for pr in ps_chunk:
                                    referenced_proc_ids.add(int(pr[1]))

                        # Ensure the first exported frame of each tab is a self-contained keyframe.
                        first_by_tab: dict[str, tuple[int, int]] = {}
                        for fr in frame_rows:
                            ftab = fr[3]
                            if ftab not in first_by_tab:
                                first_by_tab[ftab] = (int(fr[0]), int(fr[4]))
                        for ftab, (first_fid, is_kf) in first_by_tab.items():
                            if is_kf == 0:
                                active_raw, _exited, spawned_ids = self._reconstruct_active_raw(first_fid, ftab)
                                for proc_id, sample in active_raw.items():
                                    kf_rows_all.append(
                                        (first_fid, proc_id, *sample, STATE_SPAWNED if proc_id in spawned_ids else 0)
                                    )
                                referenced_proc_ids.update(active_raw.keys())
                                kf_promote_fids.append(first_fid)

                        rollup_rows = self._conn.execute(
                            "SELECT * FROM rollups WHERE bucket_ts >= ? ORDER BY bucket_ts ASC, tab ASC",
                            (cutoff,),
                        ).fetchall()
                        if rollup_rows:
                            rp_rows = self._conn.execute(
                                "SELECT * FROM rollup_procs WHERE bucket_ts >= ?",
                                (cutoff,),
                            ).fetchall()
                            for rpr in rp_rows:
                                referenced_proc_ids.add(int(rpr[2]))

                        if referenced_proc_ids:
                            ref_list = sorted(referenced_proc_ids)
                            for offset in range(0, len(ref_list), 400):
                                chunk = ref_list[offset : offset + 400]
                                in_ph = ",".join("?" for _ in chunk)
                                pm_rows_all.extend(
                                    self._conn.execute(
                                        "SELECT proc_id, pid, created_key, created, name, exe, cmdline, "
                                        "stack, description, first_ts, last_ts "
                                        f"FROM proc_meta WHERE proc_id IN ({in_ph})",
                                        chunk,
                                    ).fetchall()
                                )

                # All destination SQLite creation and writes occur completely outside self._lock.
                dest_conn = sqlite3.connect(str(tmp_path), isolation_level=None)
                dest_conn.execute("PRAGMA journal_mode=DELETE")
                dest_conn.execute("PRAGMA synchronous=OFF")
                dest_conn.execute("BEGIN")
                for statement in _SCHEMA_SQL.strip().split(";"):
                    stmt = statement.strip()
                    if stmt:
                        dest_conn.execute(stmt)

                meta_dict = {k: v for k, v in meta_rows}
                meta_dict["mode"] = "clip"
                dest_conn.executemany(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                    list(meta_dict.items()),
                )

                if frame_rows:
                    placeholders = ", ".join("?" for _ in range(len(_SENSOR_KEYS) + 9))
                    dest_conn.executemany(
                        f"INSERT INTO frames ({all_frame_cols}) VALUES ({placeholders})",
                        frame_rows,
                    )
                if ps_rows_all or kf_rows_all:
                    ps_placeholders = ", ".join("?" for _ in range(len(_PROC_SAMPLE_COLS) + 3))
                    if ps_rows_all:
                        dest_conn.executemany(
                            f"INSERT OR REPLACE INTO proc_samples ({ps_cols}) VALUES ({ps_placeholders})",
                            ps_rows_all,
                        )
                    if kf_rows_all:
                        dest_conn.executemany(
                            f"INSERT OR REPLACE INTO proc_samples ({ps_cols}) VALUES ({ps_placeholders})",
                            kf_rows_all,
                        )
                for first_fid in kf_promote_fids:
                    dest_conn.execute(
                        "UPDATE frames SET is_keyframe = 1 WHERE frame_id = ?",
                        (first_fid,),
                    )
                if rollup_rows:
                    r_ph = ", ".join("?" for _ in range(len(rollup_rows[0])))
                    dest_conn.executemany(f"INSERT INTO rollups VALUES ({r_ph})", rollup_rows)
                if rp_rows:
                    rp_ph = ", ".join("?" for _ in range(len(rp_rows[0])))
                    dest_conn.executemany(f"INSERT INTO rollup_procs VALUES ({rp_ph})", rp_rows)
                if pm_rows_all:
                    dest_conn.executemany(
                        "INSERT INTO proc_meta "
                        "(proc_id, pid, created_key, created, name, exe, cmdline, "
                        "stack, description, first_ts, last_ts) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        pm_rows_all,
                    )
                dest_conn.execute("COMMIT")

            frames_cnt = int(dest_conn.execute("SELECT COUNT(*) FROM frames").fetchone()[0])
            rollups_cnt = int(dest_conn.execute("SELECT COUNT(*) FROM rollups").fetchone()[0])
            dest_conn.close()
            dest_conn = None

            # Remove any stale WAL/SHM sidecars if destination previously held a WAL DB.
            for sidecar_suffix in ("-wal", "-shm"):
                sidecar = Path(str(resolved_dest) + sidecar_suffix)
                if sidecar.exists():
                    try:
                        sidecar.unlink()
                    except OSError:
                        pass

            os.replace(tmp_path, resolved_dest)
            size_bytes = resolved_dest.stat().st_size
            return {
                "path": str(resolved_dest),
                "bytes": int(size_bytes),
                "frames": frames_cnt,
                "rollups": rollups_cnt,
            }
        finally:
            if dest_conn is not None:
                dest_conn.close()
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
