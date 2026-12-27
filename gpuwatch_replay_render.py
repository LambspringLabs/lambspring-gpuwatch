"""Rich Instant Replay wall renderer for GPUWatch / CPUWatch.

Decoupled from SQLite storage: consumes plain dicts (frame, diff, timeline,
stats) and emits fast, zero-bloat Rich renderables for both the Tk DataWall
(desktop=True) and terminal (--console / --plain).

Read-only contract: historical rows attach ONLY ``gpuwatch_replay_process``
metadata and NEVER ``gpuwatch_process``, so live process mutation actions can
never target historical entries.
"""

from dataclasses import dataclass, field
import datetime
from functools import lru_cache
import math
import ntpath
import re

from rich import box
from rich.cells import cell_len, chop_cells, set_cell_size
from rich.console import Group
from rich.panel import Panel
from rich.segment import Segment
from rich.style import Style
from rich.text import Text

from gpuwatch_shared import MiB, describe, dur, hb, pct, pct_style, redact_summary, temp_style


REPLAY_SORTS = ("impact", "cpu", "ram", "vram", "io", "handles", "name", "pid")

_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_PRIORITIES = {64: "Idle", 0x4000: "Low", 32: "Norm", 0x8000: "Above", 128: "High", 256: "RT"}
_SPARK_BLOCKS = " ▁▂▃▄▅▆▇█"

_LINE = Segment.line()
_HEADING = Style.parse("bold cyan")
_DIM = Style.parse("dim")
_STACK = Style.parse("cyan")
_EXITED_STYLE = Style.parse("dim yellow")
_COLORS = {
    name: Style.parse(name)
    for name in ("green", "yellow", "bold red", "dim", "cyan", "bold green", "bold yellow", "bold")
}


@dataclass
class ReplayViewState:
    """Detached state consumed by the Instant Replay Rich renderer."""

    frame: dict | None = None
    diff: dict | None = None
    timeline: list[dict] = field(default_factory=list)
    cursor: int = -1
    anchor: int | None = None
    stats: dict = field(default_factory=dict)
    zoom: str = "all"
    sort: str = "impact"
    query: str = ""
    detail: bool = False
    live_ts: float | None = None
    recording_active: bool = True
    status_note: str = ""


# ---------------------------------------------------------------------------
# Basic formatting, sanitization, and flexible dict accessors
# ---------------------------------------------------------------------------

def _clean(value):
    if value is None:
        return ""
    return _CONTROL.sub(" ", str(value))


def _finite(value):
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _first(mapping, *keys, default=None):
    if not isinstance(mapping, dict):
        return default
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return default


def _first_num(mapping, *keys):
    if not isinstance(mapping, dict):
        return None
    for key in keys:
        if key in mapping and mapping[key] is not None:
            val = _finite(mapping[key])
            if val is not None:
                return val
    return None


def _fit(text, width):
    if width < 1:
        return ""
    text = _clean(text)
    if text.isascii() and len(text) <= width:
        return text.ljust(width)
    if cell_len(text) <= width:
        return set_cell_size(text, width)
    if width == 1:
        return "…"
    return set_cell_size(text, width - 1) + "…"


def _trim(text, width):
    """Truncate text to at most width cells without right-padding."""
    if width < 1:
        return ""
    text = _clean(text)
    if cell_len(text) <= width:
        return text
    if width == 1:
        return "…"
    return set_cell_size(text, width - 1).rstrip() + "…"


def _num(value, fmt=",.0f", suffix=""):
    num = _finite(value)
    return "-" if num is None else format(num, fmt) + suffix


def _bytes(value):
    num = _finite(value)
    if num is None:
        return "-"
    sign = "-" if num < 0 else ""
    mag = abs(num)
    if mag >= 2**40:
        return f"{sign}{mag / 2**40:.1f}T"
    if mag >= 2**30:
        return f"{sign}{mag / 2**30:.1f}G"
    if mag >= 2**20:
        return f"{sign}{mag / 2**20:.0f}M"
    if mag >= 1024:
        return f"{sign}{mag / 1024:.0f}K"
    return f"{sign}{mag:.0f}B"


def _signed_bytes(delta):
    num = _finite(delta)
    if num is None:
        return "-"
    if abs(num) < 1:
        return "0"
    sign = "+" if num > 0 else "-"
    mag = abs(num)
    if mag >= 2**40:
        return f"{sign}{mag / 2**40:.1f}T"
    if mag >= 2**30:
        return f"{sign}{mag / 2**30:.1f}G"
    if mag >= 2**20:
        return f"{sign}{mag / 2**20:.0f}M"
    if mag >= 1024:
        return f"{sign}{mag / 1024:.0f}K"
    return f"{sign}{mag:.0f}B"


def _signed_count(delta):
    num = _finite(delta)
    if num is None:
        return "-"
    if abs(num) < 0.5:
        return "0"
    sign = "+" if num > 0 else "-"
    mag = abs(num)
    if mag >= 1_000_000:
        return f"{sign}{mag / 1_000_000:.1f}M"
    if mag >= 10_000:
        return f"{sign}{mag / 1_000:.1f}K"
    return f"{sign}{mag:,.0f}"


def _clock(ts):
    num = _finite(ts)
    if num is None:
        return "--:--:--"
    try:
        return datetime.datetime.fromtimestamp(num).strftime("%H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return "--:--:--"


def _span_str(seconds):
    num = _finite(seconds)
    if num is None or num < 0:
        return "0s"
    total = int(round(num))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        m, s = divmod(total, 60)
        return f"{m}m" if s == 0 else f"{m}m{s:02d}s"
    h, rem = divmod(total, 3600)
    m = rem // 60
    return f"{h}h{m:02d}m"


def _rel_offset(ts, live_ts, recording_active=True):
    t = _finite(ts)
    if t is None:
        return "CLIP" if not recording_active else "-"
    ref = _finite(live_ts)
    if ref is None:
        return "CLIP" if not recording_active else "LIVE"
    age = ref - t
    if abs(age) < 1.5:
        return "LIVE" if recording_active else "CLIP"
    prefix = "-" if age > 0 else "+"
    mag = int(round(abs(age)))
    if mag < 60:
        core = f"{prefix}{mag}s"
    elif mag < 3600:
        m, s = divmod(mag, 60)
        core = f"{prefix}{m}m{s:02d}s"
    else:
        h, rem = divmod(mag, 3600)
        m = rem // 60
        core = f"{prefix}{h}h{m:02d}m"
    return core if recording_active else f"{core} CLIP"


def _zoom_label(zoom, stats=None):
    if zoom == "high_res":
        return str(_first(stats, "high_res_label", default="30m 1s"))
    return str(_first(stats, "all_label", default="ALL 6h"))


def _entry_ts(entry):
    return _first_num(entry, "ts", "timestamp")


def _timeline_live_ts(state):
    if state.live_ts is not None:
        val = _finite(state.live_ts)
        if val is not None:
            return val
    if state.timeline:
        val = _entry_ts(state.timeline[-1])
        if val is not None:
            return val
    val = _first_num(state.stats, "newest_ts", "last_ts", "end_ts")
    if val is not None:
        return val
    return _entry_ts(state.frame)


def _cursor_entry(state):
    if state.timeline and 0 <= state.cursor < len(state.timeline):
        return state.timeline[state.cursor]
    return None


def _is_rollup(frame, entry=None):
    for src in (frame, entry):
        if not isinstance(src, dict):
            continue
        if src.get("is_rollup") is True:
            return True
        tier = str(src.get("tier") or "").lower()
        if "rollup" in tier or "10s" in tier:
            return True
    return False


def _spike_tags(entry):
    if not isinstance(entry, dict):
        return []
    raw = _first(entry, "spike_reasons", "spike_tags", "reasons", "tags", "spikes")
    if raw is None:
        return []
    if isinstance(raw, str):
        return [_clean(part).strip() for part in raw.split(",") if part.strip()]
    if isinstance(raw, (list, tuple, set)):
        return [_clean(part).strip() for part in raw if str(part).strip()]
    return []


def _frame_has_gpu(frame, diff=None, rows=()):
    """Return True when real NVIDIA/GPU telemetry is present (never fabricate)."""
    gpu_keys = ("util", "util_gpu", "gpu_util", "used", "vram_used", "mem_used", "gpu_mem_used",
                "total", "vram_total", "mem_total", "gpu_mem_total", "copy", "copy_max", "copy_pct",
                "util_copy", "gpu_copy_max", "temp", "gpu_temp", "power", "power_w", "gpu_power")
    flat_gpu_keys = ("gpu_util", "util_gpu", "vram_used", "vram_total", "gpu_mem_used", "gpu_mem_total",
                     "gpu_copy_max", "gpu_temp", "gpu_power", "gpu_3d_max", "gpu_compute_max",
                     "gpu_local_sum", "gpu_shared_sum")
    sources = []
    flat_sources = []
    if isinstance(frame, dict):
        if isinstance(frame.get("gpu"), dict):
            sources.append(frame["gpu"])
        if isinstance(frame.get("sensors"), dict):
            if isinstance(frame["sensors"].get("gpu"), dict):
                sources.append(frame["sensors"]["gpu"])
            flat_sources.append(frame["sensors"])
    if isinstance(diff, dict):
        for side in ("before", "after"):
            node = diff.get(side)
            if isinstance(node, dict) and isinstance(node.get("gpu"), dict):
                sources.append(node["gpu"])
        if isinstance(diff.get("gpu"), dict):
            sources.append(diff["gpu"])
        if isinstance(diff.get("sensors"), dict):
            if isinstance(diff["sensors"].get("gpu"), dict):
                sources.append(diff["sensors"]["gpu"])
            flat_sources.append(diff["sensors"])
    for src, keyset in [(s, gpu_keys) for s in sources] + [(s, flat_gpu_keys) for s in flat_sources]:
        for key in keyset:
            val = src.get(key)
            if isinstance(val, dict):
                if any(_finite(val.get(k)) is not None for k in ("before", "after", "delta", "old", "new")):
                    return True
            elif _finite(val) is not None:
                return True
    for row in rows:
        if not isinstance(row, dict):
            continue
        if _proc_vram(row) is not None or _proc_gpu(row) is not None:
            return True
        if _first_num(row, "d_vram", "delta_vram", "vram_delta") is not None:
            return True
    return False


# ---------------------------------------------------------------------------
# Process dict extraction, filtering, sorting, and read-only line mapping
# ---------------------------------------------------------------------------

def _proc_entry(row):
    e = row.get("e") if isinstance(row, dict) else None
    return e if isinstance(e, dict) else {}


def replay_process_key(row):
    """Extract stable (pid, created) identity preserving integer FILETIME precision."""
    if not isinstance(row, dict):
        return (None, None)
    e = _proc_entry(row)
    pid = row.get("pid")
    if pid is None:
        pid = e.get("pid")
    created = row.get("filetime")
    if created is None:
        created = row.get("created")
    if created is None:
        created = e.get("filetime")
    if created is None:
        created = e.get("created")
    if created is None:
        after = row.get("after")
        before = row.get("before")
        if isinstance(after, dict):
            created = _first(after, "filetime", "created")
        if created is None and isinstance(before, dict):
            created = _first(before, "filetime", "created")
    return (pid, created)


def _proc_name(row):
    e = _proc_entry(row)
    name = _first(row, "name") or _first(e, "name")
    if not name:
        for sub in ("after", "now", "process", "before"):
            node = row.get(sub)
            if isinstance(node, dict):
                name = _first(node, "name") or _first(_proc_entry(node), "name")
                if name:
                    break
    if not name and row.get("pid") is not None:
        return f"pid {row['pid']}"
    return _clean(name or "-")


def _proc_cpu(row):
    e = _proc_entry(row)
    val = _first_num(row, "cpu", "cpu_pct", "now_cpu", "after_cpu")
    if val is None:
        val = _first_num(e, "cpu", "cpu_pct")
    if val is None and isinstance(row.get("after"), dict):
        val = _first_num(row["after"], "cpu", "cpu_pct")
    return val


def _proc_ram(row):
    e = _proc_entry(row)
    val = _first_num(row, "mem", "ram", "private", "rss", "mem_bytes", "ram_bytes", "now_ram", "now_mem", "after_mem")
    if val is None:
        val = _first_num(e, "mem", "ram", "rss")
    if val is None and isinstance(row.get("after"), dict):
        val = _first_num(row["after"], "mem", "ram", "private", "rss")
    return val


def _proc_vram(row):
    e = _proc_entry(row)
    val = _first_num(row, "vram", "vram_local", "local", "vram_ded", "vram_bytes", "gpu_mem", "now_vram", "after_vram")
    if val is None:
        val = _first_num(e, "vram", "vram_local", "local", "vram_ded")
    if val is None and isinstance(row.get("after"), dict):
        val = _first_num(row["after"], "vram", "vram_local", "local", "vram_ded")
    return val


def _proc_vram_shared(row):
    val = _first_num(row, "vram_shared", "shared", "sh", "sh_bytes")
    if val is None and isinstance(row.get("after"), dict):
        val = _first_num(row["after"], "vram_shared", "shared", "sh")
    return val


def _proc_gpu(row):
    val = _first_num(row, "gpu", "gpu_util", "gpu_pct", "now_gpu", "after_gpu")
    if val is None and isinstance(row.get("after"), dict):
        val = _first_num(row["after"], "gpu", "gpu_util", "gpu_pct")
    return val


def _proc_io(row):
    val = _first_num(row, "io", "io_bps", "now_io", "after_io")
    if val is None:
        r = _first_num(row, "read", "read_bps")
        w = _first_num(row, "write", "write_bps")
        if r is not None or w is not None:
            val = (r or 0.0) + (w or 0.0)
    if val is None and isinstance(row.get("after"), dict):
        val = _first_num(row["after"], "io", "io_bps")
    return val


def _proc_handles(row):
    val = _first_num(row, "handles", "hnd", "now_handles", "after_handles")
    if val is None and isinstance(row.get("after"), dict):
        val = _first_num(row["after"], "handles", "hnd")
    return val


def _proc_threads(row):
    e = _proc_entry(row)
    val = _first_num(row, "threads", "thr")
    if val is None:
        val = _first_num(e, "threads")
    return val


def _proc_stack_text(row):
    e = _proc_entry(row)
    raw = _first(row, "stack")
    if raw is None:
        raw = _first(e, "stack")
    if raw is None and isinstance(row.get("after"), dict):
        raw = _first(row["after"], "stack")
    if isinstance(raw, str):
        return _clean(raw)
    if isinstance(raw, (list, tuple)):
        return _clean(",".join(str(x) for x in raw if x))
    return ""


def _proc_cmdline_parts(row):
    e = _proc_entry(row)
    raw = _first(row, "cmdline")
    if raw is None:
        raw = _first(e, "cmdline")
    if raw is None and isinstance(row.get("after"), dict):
        raw = _first(row["after"], "cmdline")
    if raw is None and isinstance(row.get("before"), dict):
        raw = _first(row["before"], "cmdline")
    if isinstance(raw, str):
        return raw.split() if raw.strip() else []
    if isinstance(raw, (list, tuple)):
        return [str(x) for x in raw]
    return []


def _proc_exe(row):
    e = _proc_entry(row)
    exe = _first(row, "exe", "path") or _first(e, "exe", "path")
    if not exe and isinstance(row.get("after"), dict):
        exe = _first(row["after"], "exe", "path")
    if not exe and isinstance(row.get("before"), dict):
        exe = _first(row["before"], "exe", "path")
    return _clean(exe) if exe else ""


def _proc_desc(row, detail=False):
    e = _proc_entry(row)
    if detail:
        desc = _first(row, "detail_description") or _first(e, "detail_description")
        if desc:
            return _clean(desc)
    desc = _first(row, "description", "what") or _first(e, "description", "what")
    if desc is None and isinstance(row.get("after"), dict):
        desc = _first(row["after"], "description", "what")
    if desc is None and isinstance(row.get("before"), dict):
        desc = _first(row["before"], "description", "what")
    if desc is None:
        synth = {
            "name": _proc_name(row),
            "exe": _proc_exe(row) or None,
            "cmdline": _proc_cmdline_parts(row),
            "cwd": _first(row, "cwd") or _first(e, "cwd"),
            "parent": _first(row, "parent") or _first(e, "parent"),
            "ppid": _first(row, "ppid") or _first(e, "ppid"),
            "services": _first(row, "services") or _first(e, "services"),
            "denied": bool(_first(row, "denied", default=False) or _first(e, "denied", default=False)),
        }
        desc = describe(synth, detail=detail)
    else:
        desc = redact_summary(_clean(desc))
        if detail:
            exe = _proc_exe(row)
            cwd = _clean(_first(row, "cwd") or _first(e, "cwd") or "")
            parent = _clean(_first(row, "parent") or _first(e, "parent") or "")
            ppid = _first(row, "ppid") or _first(e, "ppid")
            extras = []
            if exe and exe not in desc:
                extras.append(f"[exe {exe}]")
            if cwd and cwd not in desc:
                extras.append(f"[cwd {cwd}]")
            if parent and parent not in desc:
                extras.append(f"[parent {parent} ({ppid})]" if ppid is not None else f"[parent {parent}]")
            if extras:
                desc = (desc + "   " + " ".join(extras)).strip()
    return _clean(desc)


def _matches_query(row, needle):
    if not needle:
        return True
    e = _proc_entry(row)
    pid = row.get("pid")
    services = _first(row, "services") or _first(e, "services")
    if isinstance(services, (list, tuple)):
        services_text = " ".join(str(s) for s in services)
    else:
        services_text = str(services or "")
    cmdline = _first(row, "cmdline") or _first(e, "cmdline")
    if isinstance(cmdline, (list, tuple)):
        cmdline_text = " ".join(str(c) for c in cmdline)
    else:
        cmdline_text = str(cmdline or "")
    fields = (
        str(pid) if pid is not None else "",
        _proc_name(row),
        _proc_exe(row),
        cmdline_text,
        _proc_stack_text(row),
        services_text,
        _proc_desc(row, detail=False),
    )
    return any(needle in field.casefold() for field in fields if field)


def filter_replay_processes(processes, query):
    """Filter historical process or change dicts by PID, name, path, cmdline, stack, or description."""
    items = list(processes or ())
    needle = (query or "").strip().casefold()
    if not needle:
        return items
    return [row for row in items if _matches_query(row, needle)]


def _extract_diff_scores(diff):
    """Build a (pid, created) -> impact score dict from a diff_frames result."""
    scores = {}
    if not isinstance(diff, dict):
        return scores
    changes = _first(diff, "changes", "top_changes", "processes", default=()) or ()
    for item in changes:
        if not isinstance(item, dict):
            continue
        score = _first_num(item, "score", "impact", "impact_score")
        if score is None:
            d_cpu = abs(_first_num(item, "d_cpu", "delta_cpu", "cpu_delta") or 0.0)
            d_ram = abs(_first_num(item, "d_ram", "d_mem", "delta_ram", "delta_mem", "ram_delta", "mem_delta") or 0.0)
            d_vram = abs(_first_num(item, "d_vram", "delta_vram", "vram_delta") or 0.0)
            d_io = abs(_first_num(item, "d_io", "delta_io", "io_delta") or 0.0)
            d_hnd = abs(_first_num(item, "d_handles", "d_hnd", "delta_handles", "handles_delta") or 0.0)
            status = _change_status(item)
            bonus = 15.0 if status in ("spawned", "exited") else 0.0
            score = (
                bonus
                + d_cpu * 1.5
                + (d_ram / (256 * MiB)) * 10.0
                + (d_vram / (256 * MiB)) * 12.0
                + (d_io / (32 * MiB)) * 8.0
                + (d_hnd / 200.0) * 5.0
            )
        key = replay_process_key(item)
        prev = scores.get(key, -1.0)
        if score > prev:
            scores[key] = score
        pid = item.get("pid")
        if pid is not None and score > scores.get(pid, -1.0):
            scores[pid] = score
    return scores


def _lookup_score(row, diff_scores):
    if diff_scores:
        key = replay_process_key(row)
        raw = diff_scores.get(key)
        if raw is None and row.get("pid") is not None:
            raw = diff_scores.get(row.get("pid"))
        if isinstance(raw, dict):
            raw = _first_num(raw, "score", "impact", "impact_score")
        score = _finite(raw)
        if score is not None:
            return score
    return _first_num(row, "impact", "score", "impact_score") or 0.0


def sort_replay_processes(processes, sort, diff_scores=None):
    """Sort historical process rows by any mode in REPLAY_SORTS."""
    items = list(processes or ())
    mode = sort if sort in REPLAY_SORTS else "impact"

    def pid_of(row):
        val = row.get("pid")
        return val if isinstance(val, int) else 0

    if mode == "pid":
        return sorted(items, key=lambda r: (r.get("pid") is None, pid_of(r)))
    if mode == "name":
        return sorted(items, key=lambda r: (not _proc_name(r) or _proc_name(r) == "-",
                                            _proc_name(r).casefold(), pid_of(r)))
    if mode == "cpu":
        return sorted(items, key=lambda r: (_proc_cpu(r) is None, -(_proc_cpu(r) or 0.0),
                                            -(_proc_vram(r) or 0.0), -(_proc_ram(r) or 0.0), pid_of(r)))
    if mode == "ram":
        return sorted(items, key=lambda r: (_proc_ram(r) is None, -(_proc_ram(r) or 0.0),
                                            -(_proc_cpu(r) or 0.0), pid_of(r)))
    if mode == "vram":
        return sorted(items, key=lambda r: (_proc_vram(r) is None, -(_proc_vram(r) or 0.0),
                                            -(_proc_gpu(r) or 0.0), -(_proc_ram(r) or 0.0), pid_of(r)))
    if mode == "io":
        return sorted(items, key=lambda r: (_proc_io(r) is None, -(_proc_io(r) or 0.0),
                                            -(_proc_cpu(r) or 0.0), pid_of(r)))
    if mode == "handles":
        return sorted(items, key=lambda r: (_proc_handles(r) is None, -(_proc_handles(r) or 0.0),
                                            -(_proc_ram(r) or 0.0), pid_of(r)))
    # Default: "impact" puts top diff culprits first, then active CPU / VRAM / RAM.
    return sorted(
        items,
        key=lambda r: (
            -_lookup_score(r, diff_scores),
            bool(r.get("exited")),
            -(_proc_cpu(r) or 0.0),
            -(_proc_vram(r) or 0.0),
            -(_proc_ram(r) or 0.0),
            pid_of(r),
        ),
    )


@lru_cache(maxsize=4096)
def _replay_identity_style(key, exited=False, dim=False):
    """Cached read-only replay row identity style. Never uses gpuwatch_process."""
    if exited:
        return Style(color="yellow", dim=True, meta={"gpuwatch_replay_process": key})
    if dim:
        return Style(dim=True, meta={"gpuwatch_replay_process": key})
    return Style(meta={"gpuwatch_replay_process": key})


def map_replay_lines(lines, rows) -> dict[int, tuple]:
    """Map 1-based rendered line numbers to (pid, created) via read-only replay metadata."""
    if rows is None:
        known = None
    else:
        known = set()
        for row in rows:
            if isinstance(row, dict):
                known.add(replay_process_key(row))
            elif isinstance(row, (tuple, list)) and len(row) == 2:
                known.add((row[0], row[1]))
    result = {}
    for number, segments in enumerate(lines, 1):
        for segment in segments:
            if segment.style is None:
                continue
            identity = segment.style.meta.get("gpuwatch_replay_process")
            if identity is not None:
                key = tuple(identity)
                if known is None or key in known:
                    result[number] = key
                    break
    return result


def _storage_label(stats):
    raw_mode = _clean(_first(stats, "mode", "storage", "storage_mode", "db_mode") or "").strip()
    raw_path = _clean(_first(stats, "db_path", "path") or "").strip()
    low = raw_mode.lower()
    if low == "memory":
        return ":memory:"
    if low == "wal":
        return "WAL"
    if low == "clip":
        return ntpath.basename(raw_path) if raw_path else "CLIP"
    if raw_mode:
        return raw_mode
    if raw_path:
        return ntpath.basename(raw_path)
    return ""

# ---------------------------------------------------------------------------
# Section 1: Header
# ---------------------------------------------------------------------------

def render_replay_header(state: ReplayViewState, width: int):
    frame = state.frame if isinstance(state.frame, dict) else {}
    meta = frame.get("meta") if isinstance(frame.get("meta"), dict) else {}
    system = frame.get("system") if isinstance(frame.get("system"), dict) else {}
    gpu = frame.get("gpu") if isinstance(frame.get("gpu"), dict) else {}
    stats = state.stats if isinstance(state.stats, dict) else {}
    entry = _cursor_entry(state)

    host = _clean(_first(meta, "host", "hostname") or _first(system, "host") or _first(stats, "host", "hostname") or "-")
    cpu_label = _clean(_first(meta, "cpu", "brand", "cpu_brand", "cpu_name")
                       or _first(system, "brand")
                       or _first(stats, "cpu_brand", "cpu", "brand") or "")
    gpu_label = _clean(_first(meta, "gpu", "gpu_name")
                       or _first(gpu, "name", "gpu_name")
                       or _first(stats, "gpu_name", "gpu") or "")

    play_ts = _entry_ts(frame)
    if play_ts is None and entry is not None:
        play_ts = _entry_ts(entry)
    live_ts = _timeline_live_ts(state)
    clock_str = _clock(play_ts)
    rel_str = _rel_offset(play_ts, live_ts, state.recording_active)

    has_frame = bool(state.frame) or entry is not None
    rollup = _is_rollup(frame, entry)
    tier_label = ("10s ROLLUP" if rollup else "1s HIGH-RES") if has_frame else "NO FRAMES"
    tier_style = ("bold yellow" if rollup else "bold cyan") if has_frame else "dim"
    source_tab = str(_first(frame, "tab") or _first(entry, "tab") or "").lower()
    tab_pill = "[GPU]" if source_tab == "gpu" else ("[CPU]" if source_tab == "cpu" else "")
    tab_style = "bold green" if source_tab == "gpu" else "bold cyan"

    # Build right-side status badges first so we can budget space for host/CPU/GPU cleanly.
    right_parts = [
        (f"   {clock_str} ", "bold"),
        (rel_str, "bold green" if rel_str == "LIVE" else ("bold yellow" if "CLIP" in rel_str else "bold magenta")),
        ("  ", ""),
        (f"[{tier_label}]", tier_style),
    ]
    if tab_pill:
        right_parts.extend([(" ", ""), (tab_pill, tab_style)])
    right_parts.append(("  READ-ONLY HISTORY", "bold yellow"))
    right_len = sum(cell_len(txt) for txt, _ in right_parts)

    eff_width = max(20, width - 1)
    line1 = Text(no_wrap=True)
    line1.append(" REPLAY ", style="bold black on magenta")
    hw_parts = [host]
    if cpu_label:
        hw_parts.append(cpu_label)
    if gpu_label:
        hw_parts.append(gpu_label)
    hw_budget = max(12, eff_width - 10 - right_len)
    line1.append("  " + _trim("  |  ".join(hw_parts), hw_budget), style="bold")
    for txt, sty in right_parts:
        line1.append(txt, style=sty)
    if line1.cell_len > eff_width:
        line1.truncate(eff_width, overflow="ellipsis")

    # Line 2: zoom mode, recording footprint, storage mode, anchor / clip notice.
    frames_count = _first_num(stats, "frames", "frame_count", "high_res_frames", "raw_frames")
    rollups_count = _first_num(stats, "rollups", "rollup_count", "rollup_frames")
    if frames_count is None and state.timeline:
        frames_count = sum(1 for item in state.timeline if not _is_rollup(item))
    if rollups_count is None and state.timeline:
        rollups_count = sum(1 for item in state.timeline if _is_rollup(item))
    db_bytes = _first_num(stats, "db_bytes", "size_bytes", "bytes", "footprint_bytes", "memory_bytes")
    mode = _storage_label(stats)

    line2 = Text(no_wrap=True)
    line2.append(f" zoom {_zoom_label(state.zoom, stats)}", style="cyan")
    footprint_bits = []
    if frames_count is not None or rollups_count is not None:
        f_txt = f"{int(frames_count or 0):,} frames"
        if (rollups_count or 0) > 0 or "rollups" in stats or "rollup_count" in stats:
            f_txt += f" + {int(rollups_count or 0):,} rollups"
        footprint_bits.append(f_txt)
    if db_bytes is not None:
        footprint_bits.append(hb(db_bytes))
    if mode:
        footprint_bits.append(mode)
    if footprint_bits:
        line2.append("  |  " + "  |  ".join(footprint_bits), style="dim")
    if not state.recording_active:
        line2.append("  |  CLIP FILE", style="yellow")
    if state.anchor is not None and 0 <= state.anchor < len(state.timeline):
        anchor_ts = _entry_ts(state.timeline[state.anchor])
        line2.append(f"  |  anchor ◆ {_clock(anchor_ts)}", style="bold cyan")
    if not has_frame:
        line2.append("  |  No frames recorded yet", style="dim")

    if line2.cell_len > eff_width:
        line2.truncate(eff_width, overflow="ellipsis")

    return Group(line1, line2)


# ---------------------------------------------------------------------------
# Section 2: Timeline Scrubber & Sparkline Panel
# ---------------------------------------------------------------------------

def _timeline_metric_value(entry, prefer_gpu):
    if prefer_gpu:
        val = _first_num(entry, "gpu", "gpu_util", "util_gpu")
        if val is not None:
            return val
    val = _first_num(entry, "cpu", "cpu_util", "cpu_utility", "utility", "cpu_busy", "busy")
    if val is not None:
        return val
    return _first_num(entry, "gpu", "gpu_util", "util_gpu")


def _spark_glyph(value):
    if value is None:
        return " "
    clamped = max(0.0, min(100.0, float(value)))
    if clamped <= 0.0:
        return " "
    idx = max(1, min(8, int(round(clamped / 100.0 * 8))))
    return _SPARK_BLOCKS[idx]


def _build_timeline_cells(timeline, slots):
    n = len(timeline)
    if n == 0:
        return []
    if n <= slots:
        cells = []
        for i, entry in enumerate(timeline):
            has_gap = bool(entry.get("gap_before"))
            if has_gap and (len(cells) + (n - i)) < slots:
                cells.append({"gap_only": True, "has_gap": True, "indices": (), "entries": ()})
                cells.append({"gap_only": False, "has_gap": False, "indices": (i,), "entries": (entry,)})
            else:
                cells.append({"gap_only": False, "has_gap": has_gap, "indices": (i,), "entries": (entry,)})
        return cells
    cells = []
    for bucket in range(slots):
        start = (bucket * n) // slots
        end = ((bucket + 1) * n) // slots
        chunk = timeline[start:end]
        cells.append({
            "gap_only": False,
            "has_gap": any(bool(e.get("gap_before")) for e in chunk),
            "indices": range(start, end),
            "entries": chunk,
        })
    return cells


class _TimelineBody:
    """Measure against Panel's exact options.max_width so timeline rows never wrap."""

    def __init__(self, state: ReplayViewState, hint_width: int):
        self.state = state
        self.hint_width = hint_width

    def __rich_console__(self, console, options):
        state = self.state
        timeline = state.timeline or []
        inner = max(12, options.max_width)
        prefix_len = 6
        outer_est = inner + 4
        slots = max(24, outer_est - 22) if outer_est >= 46 else max(1, inner - prefix_len)
        slots = min(slots, max(1, inner - prefix_len))

        frame_tab = str((state.frame or {}).get("tab") or "").lower()
        has_any_gpu = any(_first_num(e, "gpu", "gpu_util", "util_gpu") is not None for e in timeline)
        has_any_cpu = any(_first_num(e, "cpu", "cpu_util", "cpu_utility", "utility", "cpu_busy", "busy") is not None
                          for e in timeline)
        prefer_gpu = (frame_tab == "gpu" and has_any_gpu) or (not has_any_cpu and has_any_gpu)

        cells = _build_timeline_cells(timeline, slots)
        n = len(timeline)
        cursor = state.cursor if 0 <= state.cursor < n else -1
        anchor = state.anchor if (state.anchor is not None and 0 <= state.anchor < n) else None

        row1 = Text(" " * prefix_len, no_wrap=True)
        row2 = Text("GPU   " if prefer_gpu else "CPU   ", style="bold cyan", no_wrap=True)
        peak_val = None

        for cell in cells:
            indices = cell["indices"]
            entries = cell["entries"]
            max_spike = max(((_finite(e.get("spike_score")) or 0.0) for e in entries), default=0.0)
            if cursor != -1 and cursor in indices:
                row1.append("▼", style="bold white on magenta")
            elif anchor is not None and anchor in indices:
                row1.append("◆", style="bold cyan")
            elif max_spike >= 1.0:
                row1.append("▲", style="bold red" if max_spike >= 2.0 else "bold yellow")
            else:
                row1.append(" ")

            if cell["gap_only"] or cell["has_gap"]:
                row2.append("·", style="dim")
                for e in entries:
                    val = _timeline_metric_value(e, prefer_gpu)
                    if val is not None and (peak_val is None or val > peak_val):
                        peak_val = val
            else:
                vals = [v for v in (_timeline_metric_value(e, prefer_gpu) for e in entries) if v is not None]
                val = max(vals) if vals else None
                if val is not None and (peak_val is None or val > peak_val):
                    peak_val = val
                row2.append(_spark_glyph(val), style=pct_style(val) if val is not None else "dim")

        if peak_val is not None:
            peak_str = f"  peak {peak_val:.0f}%"
            if row2.cell_len + len(peak_str) <= inner:
                row2.append(peak_str, style=pct_style(peak_val))

        live_ts = _timeline_live_ts(state)
        oldest_ts = _entry_ts(timeline[0])
        newest_ts = _entry_ts(timeline[-1])
        cur_entry = timeline[cursor] if cursor != -1 else None
        cur_ts = _entry_ts(state.frame) if _entry_ts(state.frame) is not None else _entry_ts(cur_entry)

        old_rel = _rel_offset(oldest_ts, live_ts, state.recording_active)
        left_str = f"{_clock(oldest_ts)} ({old_rel})" if inner >= 72 else _clock(oldest_ts)
        if state.recording_active and live_ts is not None and newest_ts is not None and abs(live_ts - newest_ts) < 2.0:
            right_str = f"{_clock(newest_ts)} LIVE" if inner >= 72 else "LIVE"
            right_style = "bold green"
        else:
            right_str = f"{_clock(newest_ts)} END" if (not state.recording_active and inner >= 72) else _clock(newest_ts)
            right_style = "dim" if state.recording_active else "yellow"

        cur_rel = _rel_offset(cur_ts, live_ts, state.recording_active)
        center_base = f"▼ {_clock(cur_ts)} ({cur_rel})" if cur_ts is not None else ""
        cur_score = _finite((cur_entry or {}).get("spike_score"))
        if cur_score is None:
            cur_score = _finite((state.frame or {}).get("spike_score"))
        tags = _spike_tags(cur_entry) or _spike_tags(state.frame)
        spike_banner = ""
        spike_banner_style = "bold red" if (cur_score or 0.0) >= 2.0 else "bold yellow"
        if (cur_score or 0.0) >= 1.0 or tags:
            spike_banner = "  SPIKE: " + (", ".join(tags) if tags else f"score {cur_score:.1f}")

        row3 = Text(no_wrap=True)
        left_w = cell_len(left_str)
        right_w = cell_len(right_str)
        avail_center = inner - left_w - right_w - 2
        if avail_center >= 8 and center_base:
            center_full = center_base + spike_banner
            if cell_len(center_full) > avail_center:
                center_full = _trim(center_full, avail_center)
                base_part = center_full
                spike_part = ""
            else:
                base_part = center_base
                spike_part = spike_banner
            center_w = cell_len(base_part) + cell_len(spike_part)
            total_pad = max(2, inner - left_w - right_w - center_w)
            left_pad = total_pad // 2
            right_pad = total_pad - left_pad
            row3.append(left_str, style="dim")
            row3.append(" " * left_pad)
            row3.append(base_part, style="bold magenta")
            if spike_part:
                row3.append(spike_part, style=spike_banner_style)
            row3.append(" " * right_pad)
            row3.append(right_str, style=right_style)
        else:
            left_fit = _trim(left_str, max(1, inner - right_w - 1))
            gap = max(1, inner - cell_len(left_fit) - right_w)
            row3.append(left_fit, style="dim")
            row3.append(" " * gap)
            row3.append(_trim(right_str, inner), style=right_style)

        if row3.cell_len > inner:
            row3.truncate(inner, overflow="ellipsis")

        yield from console.render(Group(row1, row2, row3), options)


def render_timeline(state: ReplayViewState, width: int):
    timeline = state.timeline or []
    spike_count = sum(1 for item in timeline if (_finite(item.get("spike_score")) or 0.0) >= 1.0)
    if len(timeline) >= 2:
        t0, t1 = _entry_ts(timeline[0]), _entry_ts(timeline[-1])
        span = _span_str((t1 - t0) if (t0 is not None and t1 is not None) else 0)
    elif len(timeline) == 1:
        span = "1 frame"
    else:
        span = "empty"

    spike_word = "spike" if spike_count == 1 else "spikes"
    title = Text(f"timeline | {span} | {spike_count} {spike_word} | [←/→] step  [ / ] spike  [z] zoom")

    if not timeline:
        body = Group(
            Text("No recorded timeline frames yet.", style="dim"),
            Text(
                "Waiting for flight recorder samples..."
                if state.recording_active
                else "Open a recorded .sqlite clip with --replay <file>.",
                style="dim",
            ),
        )
        return Panel(body, title=title, title_align="left", box=box.ROUNDED, padding=(0, 1))

    return Panel(_TimelineBody(state, width), title=title, title_align="left", box=box.ROUNDED, padding=(0, 1))


# ---------------------------------------------------------------------------
# Section 3: Sensor Delta Strip
# ---------------------------------------------------------------------------

def _flat_safe_keys(section, keys):
    if section != "gpu":
        return keys
    ambiguous = {"util", "used", "total", "mem_used", "mem_total", "temp", "power", "power_w", "copy", "copy_pct"}
    return tuple(k for k in keys if k not in ambiguous)


def _extract_sensor_pair(state, section, *keys):
    """Return (before, after, delta) from diff and/or current frame."""
    frame = state.frame if isinstance(state.frame, dict) else {}
    diff = state.diff if isinstance(state.diff, dict) else None
    flat_keys = _flat_safe_keys(section, keys)

    def read_section(root):
        if not isinstance(root, dict):
            return None
        node = root.get(section)
        if isinstance(node, dict):
            val = _first_num(node, *keys)
            if val is not None:
                return val
        sensors = root.get("sensors")
        if isinstance(sensors, dict):
            sub = sensors.get(section)
            if isinstance(sub, dict):
                val = _first_num(sub, *keys)
                if val is not None:
                    return val
            if flat_keys:
                val = _first_num(sensors, *flat_keys)
                if val is not None:
                    return val
        if flat_keys:
            return _first_num(root, *flat_keys)
        return None

    before = after = delta = None
    if diff is not None:
        # 1) Check structured sensor diff maps: diff[section], diff["sensors"][section], diff["sensors"], diff["deltas"]
        containers = []
        if isinstance(diff.get(section), dict):
            containers.append((diff[section], keys, False))
        if isinstance(diff.get(f"{section}_diff"), dict):
            containers.append((diff[f"{section}_diff"], keys, True))
        if isinstance(diff.get("sensors"), dict):
            if isinstance(diff["sensors"].get(section), dict):
                containers.append((diff["sensors"][section], keys, False))
            if flat_keys:
                containers.append((diff["sensors"], flat_keys, False))
        if isinstance(diff.get("deltas"), dict) and flat_keys:
            containers.append((diff["deltas"], flat_keys, True))

        for container, keyset, is_delta_map in containers:
            for key in keyset:
                entry = container.get(key)
                if isinstance(entry, dict):
                    b = _first_num(entry, "before", "old", "t1")
                    a = _first_num(entry, "after", "new", "t2")
                    d = _first_num(entry, "delta", "diff", "change")
                    if b is not None or a is not None or d is not None:
                        before, after, delta = b, a, d
                        break
                elif isinstance(entry, (tuple, list)) and len(entry) >= 2:
                    before = _finite(entry[0])
                    after = _finite(entry[1])
                    delta = _finite(entry[2]) if len(entry) >= 3 else None
                    break
                elif is_delta_map:
                    d = _finite(entry)
                    if d is not None:
                        delta = d
                        break
            if before is not None or after is not None or delta is not None:
                break

        # 2) Check diff["before"] and diff["after"] snapshots.
        if before is None and isinstance(diff.get("before"), dict):
            before = read_section(diff["before"])
        if after is None and isinstance(diff.get("after"), dict):
            after = read_section(diff["after"])

    # 3) Fallback for current value from state.frame.
    if after is None:
        after = read_section(frame)

    if delta is None and before is not None and after is not None:
        delta = after - before
    elif before is None and after is not None and delta is not None:
        before = after - delta
    return before, after, delta


def _extract_sensor_str(state, section, *keys):
    frame = state.frame if isinstance(state.frame, dict) else {}
    diff = state.diff if isinstance(state.diff, dict) else None
    if isinstance(diff, dict) and isinstance(diff.get("sensors"), dict):
        for key in keys:
            entry = diff["sensors"].get(key)
            if isinstance(entry, dict):
                val = _first(entry, "after", "new", "before", "old")
                if val is not None:
                    return _clean(val)
            elif isinstance(entry, str) and entry:
                return _clean(entry)
    for root in (diff.get("after") if isinstance(diff, dict) else None, frame):
        if not isinstance(root, dict):
            continue
        for container in (root.get(section), root.get("sensors"), root):
            if isinstance(container, dict):
                val = _first(container, *keys)
                if val is not None and not isinstance(val, dict):
                    return _clean(val)
    return None


def _delta_style(delta, after, *, warn_up, bad_up, good_down, bad_after=None, warn_after=None, invert=False):
    if delta is None:
        if bad_after is not None and after is not None and after >= bad_after:
            return "bold red"
        if warn_after is not None and after is not None and after >= warn_after:
            return "yellow"
        return ""
    eff = -delta if invert else delta
    if eff >= bad_up or (not invert and bad_after is not None and after is not None and after >= bad_after and eff > 0):
        return "bold red"
    if eff >= warn_up or (not invert and warn_after is not None and after is not None and after >= warn_after and eff > 0):
        return "yellow"
    if eff <= -good_down:
        return "green"
    if eff <= -(good_down * 0.4):
        return "cyan"
    return "dim"


def _fmt_pct_delta(before, after, delta):
    if after is None and before is None:
        return "-", "dim"
    if before is None or delta is None or abs(delta) < 1.0:
        return pct(after, 0), pct_style(after)
    sign = "+" if delta > 0 else ""
    text = f"{before:.0f}% -> {after:.0f}% ({sign}{delta:.0f}%)"
    style = _delta_style(delta, after, warn_up=10, bad_up=35, good_down=15, bad_after=85, warn_after=50)
    return text, style


def _fmt_mhz_delta(before, after, delta):
    if after is None and before is None:
        return "-", "dim"
    if before is None or delta is None or abs(delta) < 25:
        return f"{after:,.0f} MHz", "cyan"
    sign = "+" if delta > 0 else ""
    text = f"{before:,.0f} -> {after:,.0f} ({sign}{delta:,.0f})"
    style = "yellow" if delta <= -500 else ("cyan" if delta >= 250 else "dim")
    return text, style


def _fmt_count_delta(before, after, delta, *, steady, warn_up, bad_up, good_down):
    if after is None and before is None:
        return "-", "dim"
    if before is None or delta is None or abs(delta) < steady:
        return _num(after, ",.0f"), ""
    text = f"{_num(before, ',.0f')} -> {_num(after, ',.0f')} ({_signed_count(delta)})"
    style = _delta_style(delta, after, warn_up=warn_up, bad_up=bad_up, good_down=good_down)
    return text, style


def _fmt_gib_delta(before, after, delta, total=None, *, steady=32 * MiB, invert=False):
    if after is None and before is None:
        return "-", "dim"
    if before is None or delta is None or abs(delta) < steady:
        if total:
            return f"{after / 2**30:.1f} / {total / 2**30:.1f}G", "bold" if not invert else ""
        return _bytes(after), ""
    if max(abs(before), abs(after)) >= 2**30:
        text = f"{before / 2**30:.1f} -> {after / 2**30:.1f}G ({_signed_bytes(delta)})"
    else:
        text = f"{_bytes(before)} -> {_bytes(after)} ({_signed_bytes(delta)})"
    style = _delta_style(delta, after, warn_up=256 * MiB, bad_up=2 * 2**30, good_down=256 * MiB, invert=invert)
    return text, style


def _fmt_rate_delta(before, after, delta):
    if after is None and before is None:
        return "-", "dim"
    if before is None or delta is None or abs(delta) < MiB:
        return f"{_bytes(after)}/s", "" if (after or 0) >= MiB else "dim"
    text = f"{_bytes(before)} -> {_bytes(after)}/s ({_signed_bytes(delta)})"
    style = _delta_style(delta, after, warn_up=20 * MiB, bad_up=150 * MiB, good_down=20 * MiB)
    return text, style


def _fmt_ms_delta(before, after, delta):
    if after is None and before is None:
        return "-", "dim"
    if before is None or delta is None or abs(delta) < 0.2:
        style = "bold red" if (after or 0) >= 50 else ("yellow" if (after or 0) >= 15 else "")
        return f"{after:.1f} ms", style
    text = f"{before:.1f} -> {after:.1f} ms"
    style = _delta_style(delta, after, warn_up=5.0, bad_up=20.0, good_down=5.0, bad_after=50.0, warn_after=15.0)
    return text, style


def _fmt_temp_delta(before, after, delta):
    if after is None and before is None:
        return "-", "dim"
    if before is None or delta is None or abs(delta) < 1.0:
        return f"{after:.0f} C", temp_style(after)
    sign = "+" if delta > 0 else ""
    text = f"{before:.0f} -> {after:.0f} C ({sign}{delta:.0f})"
    style = _delta_style(delta, after, warn_up=4.0, bad_up=10.0, good_down=4.0, bad_after=80.0, warn_after=65.0)
    return text, style


def _fmt_watts_delta(before, after, delta):
    if after is None and before is None:
        return "-", "dim"
    if before is None or delta is None or abs(delta) < 3.0:
        return f"{after:.0f} W", ""
    sign = "+" if delta > 0 else ""
    text = f"{before:.0f} -> {after:.0f} W ({sign}{delta:.0f})"
    style = _delta_style(delta, after, warn_up=30.0, bad_up=100.0, good_down=30.0)
    return text, style


def _diff_timestamps(state):
    diff = state.diff if isinstance(state.diff, dict) else None
    t1 = t2 = dt = None
    if diff is not None:
        t1 = _first_num(diff, "t1", "before_ts", "from_ts", "start_ts")
        if t1 is None and isinstance(diff.get("before"), dict):
            t1 = _entry_ts(diff["before"])
        t2 = _first_num(diff, "t2", "after_ts", "to_ts", "end_ts")
        if t2 is None and isinstance(diff.get("after"), dict):
            t2 = _entry_ts(diff["after"])
        dt = _first_num(diff, "dt", "delta_s", "duration_s", "span_s")
    if t2 is None:
        t2 = _entry_ts(state.frame)
        if t2 is None:
            t2 = _entry_ts(_cursor_entry(state))
    if dt is None and t1 is not None and t2 is not None:
        dt = max(0.0, t2 - t1)
    return t1, t2, dt


_TAB_MISMATCH_NOTE = "Anchor and playhead are on different tabs (press m to re-anchor)"


def render_sensor_diff(state: ReplayViewState, width: int):
    tab_mismatch = isinstance(state.diff, dict) and bool(state.diff.get("tab_mismatch"))
    t1, t2, dt = _diff_timestamps(state)
    if tab_mismatch:
        title = Text(f"sensors at {_clock(t2)} | tab mismatch" if t2 is not None else "sensors | tab mismatch")
    elif state.diff is not None and t1 is not None and t2 is not None:
        dt_val = 0.0 if dt is None else dt
        dt_str = f"{dt_val:.0f}s" if (dt_val >= 10 or abs(dt_val - round(dt_val)) < 0.05) else f"{dt_val:.1f}s"
        title = Text(f"changes ({_clock(t1)} -> {_clock(t2)}, dt {dt_str})")
    elif t2 is not None:
        title = Text(f"sensors at {_clock(t2)}")
    else:
        title = Text("sensors")

    if not state.frame and not state.diff:
        return Panel(Text("No sensor frame selected.", style="dim"), title=title, title_align="left",
                     box=box.ROUNDED, padding=(0, 1))
    if tab_mismatch and not state.frame:
        return Panel(Text(_TAB_MISMATCH_NOTE, style="yellow"), title=title, title_align="left",
                     box=box.ROUNDED, padding=(0, 1))

    # On tab mismatch, render current playhead sensors without misleading cross-tab deltas.
    view_state = (
        ReplayViewState(frame=state.frame, diff=None, timeline=state.timeline, cursor=state.cursor)
        if tab_mismatch
        else state
    )

    # Col 1: CPU & SCHED
    util = _fmt_pct_delta(*_extract_sensor_pair(view_state, "system", "cpu_util", "utility", "cpu_utility", "cpu_pct"))
    busy = _fmt_pct_delta(*_extract_sensor_pair(view_state, "system", "cpu_busy", "busy"))
    clk = _fmt_mhz_delta(*_extract_sensor_pair(view_state, "system", "cpu_mhz", "actual_mhz", "clock_mhz", "mhz"))
    rq = _fmt_count_delta(*_extract_sensor_pair(view_state, "system", "ready_q", "queue", "ready_queue", "processor_queue"),
                          steady=1, warn_up=2, bad_up=8, good_down=2)
    ctx = _fmt_count_delta(*_extract_sensor_pair(view_state, "system", "ctx_s", "context_s", "context_switches_s"),
                           steady=500, warn_up=25_000, bad_up=100_000, good_down=25_000)

    # Col 2: MEMORY
    _, ram_total, _ = _extract_sensor_pair(view_state, "system", "ram_total", "total", "mem_total")
    ram = _fmt_gib_delta(*_extract_sensor_pair(view_state, "system", "ram_used", "used", "mem_used"), total=ram_total)
    _, com_lim, _ = _extract_sensor_pair(view_state, "system", "commit_limit")
    commit = _fmt_gib_delta(*_extract_sensor_pair(view_state, "system", "commit_used", "commit"), total=com_lim)
    standby = _fmt_gib_delta(*_extract_sensor_pair(view_state, "system", "ram_standby", "standby"), invert=True)
    pgr = _fmt_count_delta(*_extract_sensor_pair(view_state, "system", "page_reads_s", "pg_reads_s"),
                           steady=5, warn_up=100, bad_up=1_000, good_down=100)
    npp = _fmt_gib_delta(*_extract_sensor_pair(view_state, "system", "np_pool", "nonpaged", "nonpaged_pool"), steady=4 * MiB)

    # Col 3: DISK & NET
    d_read = _fmt_rate_delta(*_extract_sensor_pair(view_state, "system", "disk_read_bps", "read_bps"))
    d_write = _fmt_rate_delta(*_extract_sensor_pair(view_state, "system", "disk_write_bps", "write_bps"))
    lat = _fmt_ms_delta(*_extract_sensor_pair(view_state, "system", "disk_lat_ms", "latency_ms", "disk_latency_ms"))
    disk_name = _extract_sensor_str(view_state, "system", "busiest_disk")
    b_act, a_act, d_act = _extract_sensor_pair(view_state, "system", "busiest_pct", "active_pct", "disk_active_pct")
    if disk_name is not None or a_act is not None:
        act_str, act_style = _fmt_pct_delta(b_act, a_act, d_act)
        busiest = (f"{disk_name} {act_str}".strip() if disk_name else act_str, act_style)
    else:
        busiest = ("-", "dim")
    b_rx, a_rx, d_rx = _extract_sensor_pair(view_state, "system", "net_rx_bps", "rx_bps")
    b_tx, a_tx, d_tx = _extract_sensor_pair(view_state, "system", "net_tx_bps", "tx_bps")
    if a_rx is None and a_tx is None:
        net = ("-", "dim")
    else:
        net_txt = f"{_bytes(a_rx)} / {_bytes(a_tx)}/s"
        big_d = None
        if d_rx is not None and abs(d_rx) >= 5 * MiB:
            big_d = d_rx
        if d_tx is not None and abs(d_tx) >= 5 * MiB and (big_d is None or abs(d_tx) > abs(big_d)):
            big_d = d_tx
        if big_d is not None:
            net_txt += f" ({_signed_bytes(big_d)})"
        max_d = max((abs(x) for x in (d_rx, d_tx) if x is not None), default=0.0)
        net_style = ("bold red" if max_d >= 100 * MiB
                     else ("yellow" if max_d >= 20 * MiB
                           else ("dim" if max((a_rx or 0), (a_tx or 0)) < 100 * 1024 else "")))
        net = (net_txt, net_style)

    # Col 4: GPU (honest non-NVIDIA handling)
    has_gpu = _frame_has_gpu(view_state.frame, view_state.diff)
    if has_gpu:
        g_util = _fmt_pct_delta(*_extract_sensor_pair(view_state, "gpu", "gpu_util", "util", "util_gpu"))
        _, vram_tot, _ = _extract_sensor_pair(view_state, "gpu", "gpu_mem_total", "vram_total", "total", "mem_total")
        g_vram = _fmt_gib_delta(*_extract_sensor_pair(view_state, "gpu", "gpu_mem_used", "vram_used", "used", "mem_used"),
                                total=vram_tot)
        g_copy = _fmt_pct_delta(*_extract_sensor_pair(view_state, "gpu", "gpu_copy_max", "copy", "copy_max", "copy_pct",
                                                      "util_copy"))
        g_temp = _fmt_temp_delta(*_extract_sensor_pair(view_state, "gpu", "gpu_temp", "temp"))
        g_pwr = _fmt_watts_delta(*_extract_sensor_pair(view_state, "gpu", "gpu_power", "power", "power_w"))
        gpu_rows = [
            ("GPU util", *g_util),
            ("VRAM", *g_vram),
            ("Copy max", *g_copy),
            ("Temp", *g_temp),
            ("Power", *g_pwr),
        ]
    else:
        gpu_rows = [("Status", "GPU unavailable", "dim")]

    columns = [
        ("CPU & SCHED", [("Utility", *util), ("Busy", *busy), ("Clock", *clk),
                         ("Ready Q", *rq), ("Context/s", *ctx)]),
        ("MEMORY", [("RAM", *ram), ("Commit", *commit), ("Standby", *standby),
                    ("Pg reads/s", *pgr), ("NP pool", *npp)]),
        ("DISK & NET", [("Disk Read", *d_read), ("Disk Write", *d_write), ("Latency", *lat),
                        ("Busiest", *busiest), ("Net RX/TX", *net)]),
        ("GPU", gpu_rows),
    ]

    inner = max(12, width - 5)
    per_line = 4 if width >= 136 else (2 if width >= 68 else 1)
    col_w = max(16, inner // per_line)
    label_w = 11
    val_w = max(4, col_w - label_w)

    lines = []
    if tab_mismatch:
        lines.append(Text(_trim(_TAB_MISMATCH_NOTE, inner), style="yellow", no_wrap=True))
    for start in range(0, 4, per_line):
        chunk = columns[start:start + per_line]
        hdr = Text(no_wrap=True)
        for heading, _ in chunk:
            hdr.append(_fit(heading, col_w), style="bold cyan")
        lines.append(hdr)
        row_count = max(len(items) for _, items in chunk)
        for i in range(row_count):
            line = Text(no_wrap=True)
            for _, items in chunk:
                if i < len(items):
                    label, value, style = items[i]
                    line.append(_fit(label, label_w), style="dim")
                    line.append(_fit(value, val_w), style=style)
                else:
                    line.append(" " * col_w)
            lines.append(line)

    return Panel(Group(*lines), title=title, title_align="left", box=box.ROUNDED, padding=(0, 1))


# ---------------------------------------------------------------------------
# Section 4: Biggest Changes Panel
# ---------------------------------------------------------------------------

def _change_status(item):
    raw = str(_first(item, "status", "kind", "state", "change", default="changed")).lower()
    if raw in ("spawned", "new", "started", "added", "+"):
        return "spawned"
    if raw in ("exited", "gone", "stopped", "removed", "-"):
        return "exited"
    return "changed"


def _signed_pct(delta):
    val = _finite(delta)
    if val is None:
        return "-"
    if abs(val) < 0.05:
        return "0%"
    sign = "+" if val > 0 else ""
    return f"{sign}{val:.1f}%"


def _change_delta_style(delta, *, warn_up, bad_up, good_down):
    val = _finite(delta)
    if val is None or abs(val) < 1e-6:
        return _DIM
    if val >= bad_up:
        return _COLORS["bold red"]
    if val >= warn_up:
        return _COLORS["yellow"]
    if val <= -good_down:
        return _COLORS["green"]
    if val <= -(good_down * 0.35):
        return _COLORS["cyan"]
    return _DIM


def _now_summary(item, has_gpu, status):
    if status == "exited":
        before = item.get("before") if isinstance(item.get("before"), dict) else {}
        was_ram = _first_num(before, "mem", "ram", "rss")
        if was_ram is None:
            d_mem = _first_num(item, "d_mem", "d_ram", "delta_mem", "delta_ram")
            if d_mem is not None and d_mem < 0:
                was_ram = abs(d_mem)
        return f"exited (was {_bytes(was_ram)})" if was_ram else "exited"
    cpu = _proc_cpu(item)
    ram = _proc_ram(item)
    vram = _proc_vram(item)
    bits = []
    if cpu is not None:
        bits.append(f"{cpu:.0f}%")
    if ram is not None:
        bits.append(_bytes(ram))
    if has_gpu and vram is not None and vram > 0:
        bits.append(f"V:{_bytes(vram)}")
    return " ".join(bits) if bits else "-"


class _BiggestChangesTable:
    """Fast direct-segment table for top process deltas with read-only replay metadata."""

    def __init__(self, changes, *, has_gpu=False, detail=False):
        self.changes = changes
        self.has_gpu = has_gpu
        self.detail = detail

    def __rich_console__(self, console, options):
        width = options.max_width
        wide = width >= 165
        name_w = 22 if wide else (16 if width >= 105 else 12)
        now_w = 21 if wide else 17

        header = f"  {'PID':>7} {'Process':<{name_w}}   ΔCPU     ΔRAM"
        if self.has_gpu:
            header += "    ΔVRAM"
        header += f"   ΔI/O/s    ΔHnd  {'Now':<{now_w}}  What it is doing"
        yield Segment(_fit(header, width), _HEADING)
        yield _LINE

        for item in self.changes:
            status = _change_status(item)
            key = replay_process_key(item)
            identity = _replay_identity_style(key, exited=(status == "exited"))
            badge = "+" if status == "spawned" else ("-" if status == "exited" else "~")
            badge_style = (
                Style(color="green", bold=True, meta={"gpuwatch_replay_process": key})
                if status == "spawned"
                else Style(color="yellow", bold=True, meta={"gpuwatch_replay_process": key})
                if status == "exited"
                else _replay_identity_style(key, dim=True)
            )

            pid = item.get("pid")
            pid_str = f"{pid:>7}" if pid is not None else "      -"
            name = _proc_name(item)
            prefix = f" {pid_str} {_fit(name, name_w)}"

            d_cpu = _first_num(item, "d_cpu", "delta_cpu", "cpu_delta")
            d_ram = _first_num(item, "d_ram", "d_mem", "delta_ram", "delta_mem", "ram_delta", "mem_delta")
            d_vram = _first_num(item, "d_vram", "delta_vram", "vram_delta")
            d_io = _first_num(item, "d_io", "delta_io", "io_delta")
            d_hnd = _first_num(item, "d_handles", "d_hnd", "delta_handles", "handles_delta")

            cpu_cell = f" {_signed_pct(d_cpu):>6}"
            ram_cell = f" {_signed_bytes(d_ram):>8}"
            vram_cell = f" {_signed_bytes(d_vram):>8}" if self.has_gpu else ""
            io_cell = f" {_signed_bytes(d_io):>8}"
            hnd_cell = f" {_signed_count(d_hnd):>7}"
            now_txt = _now_summary(item, self.has_gpu, status)
            now_cell = "  " + _fit(now_txt, now_w)

            fixed_len = (1 + cell_len(prefix) + len(cpu_cell) + len(ram_cell)
                         + len(vram_cell) + len(io_cell) + len(hnd_cell) + cell_len(now_cell))
            avail = width - fixed_len - 2
            if avail < 2:
                flat = badge + prefix + cpu_cell + ram_cell + vram_cell + io_cell + hnd_cell + now_cell
                yield Segment(_fit(flat, width), identity)
            else:
                yield Segment(badge, badge_style)
                yield Segment(prefix, identity)
                yield Segment(cpu_cell, _change_delta_style(d_cpu, warn_up=8.0, bad_up=25.0, good_down=10.0))
                yield Segment(ram_cell, _change_delta_style(d_ram, warn_up=128 * MiB, bad_up=2**30, good_down=128 * MiB))
                if self.has_gpu:
                    yield Segment(vram_cell, _change_delta_style(d_vram, warn_up=128 * MiB, bad_up=2**30, good_down=128 * MiB))
                yield Segment(io_cell, _change_delta_style(d_io, warn_up=10 * MiB, bad_up=100 * MiB, good_down=10 * MiB))
                yield Segment(hnd_cell, _change_delta_style(d_hnd, warn_up=100, bad_up=500, good_down=100))
                yield Segment(now_cell, _EXITED_STYLE if status == "exited" else _DIM)
                desc = _proc_desc(item, detail=self.detail)
                yield Segment("  " + _fit(desc, avail), _EXITED_STYLE if status == "exited" else _DIM)
            yield _LINE


def _diff_counts(diff, changes):
    spawned = _first(diff, "spawned_count", "spawned")
    if isinstance(spawned, (list, tuple, set)):
        spawned_n = len(spawned)
    elif isinstance(spawned, int) and not isinstance(spawned, bool):
        spawned_n = spawned
    else:
        spawned_n = sum(1 for item in changes if _change_status(item) == "spawned")

    exited = _first(diff, "exited_count", "exited")
    if isinstance(exited, (list, tuple, set)):
        exited_n = len(exited)
    elif isinstance(exited, int) and not isinstance(exited, bool):
        exited_n = exited
    else:
        exited_n = sum(1 for item in changes if _change_status(item) == "exited")
    return spawned_n, exited_n


def render_biggest_changes(state: ReplayViewState, width: int, max_rows: int = 8):
    diff = state.diff if isinstance(state.diff, dict) else None
    if diff is None:
        return Panel(
            Text("No baseline diff selected (step forward or pin an anchor with [m]).", style="dim"),
            title=Text("biggest changes"),
            title_align="left",
            box=box.ROUNDED,
            padding=(0, 1),
        )
    if diff.get("tab_mismatch"):
        return Panel(
            Text(_TAB_MISMATCH_NOTE, style="yellow"),
            title=Text("biggest changes"),
            title_align="left",
            box=box.ROUNDED,
            padding=(0, 1),
        )

    raw_changes = list(_first(diff, "changes", "top_changes", "processes", default=()) or ())
    spawned_n, exited_n = _diff_counts(diff, raw_changes)
    title = Text(f"biggest changes | +{spawned_n} spawned  -{exited_n} exited")

    filtered = filter_replay_processes(raw_changes, state.query)
    shown = filtered[:max(1, max_rows)] if max_rows else []
    if not shown:
        msg = ("No matching process changes for current filter."
               if state.query else "No significant process changes in this window.")
        return Panel(Text(msg, style="dim"), title=title, title_align="left", box=box.ROUNDED, padding=(0, 1))

    has_gpu = _frame_has_gpu(state.frame, diff, shown)
    body = _BiggestChangesTable(shown, has_gpu=has_gpu, detail=state.detail)
    return Panel(body, title=title, title_align="left", box=box.ROUNDED, padding=(0, 1))


# ---------------------------------------------------------------------------
# Section 5: Historical Process Table (Direct-Segment Fast Renderer)
# ---------------------------------------------------------------------------

class ReplayProcessTable:
    """Fixed-width direct-segment historical process wall with read-only replay metadata."""

    def __init__(self, rows, *, detail=False, timestamp=None, has_gpu=None):
        self.rows = list(rows or ())
        self.detail = detail
        self.timestamp = _finite(timestamp)
        self.has_gpu = _frame_has_gpu(None, None, self.rows) if has_gpu is None else bool(has_gpu)

    def __rich_console__(self, console, options):
        width = options.max_width
        wide = width >= 170
        full = width >= 122
        name_w = 24 if wide else (18 if width >= 95 else 12)
        show_vram = self.has_gpu
        show_krn = not show_vram and full
        show_ws = wide and (not show_vram or width >= 210)
        show_rw = wide and (not show_vram or width >= 210)
        show_prio = wide
        stack_w = 22 if wide else (14 if full else 0)

        header = f"{'PID':>7} {'Process':<{name_w}}   CPU%"
        if show_vram:
            header += "  GPU%    VRAM"
            if wide:
                header += "  ShVRAM"
        if show_krn:
            header += "   Krn%"
        header += "     Mem"
        if show_ws:
            header += "      WS"
        if wide:
            header += "  Commit"
        header += "   Thr     Hnd   I/O/s"
        if show_rw:
            header += "  Read/s Write/s"
        if show_prio:
            header += "   Prio/E"
        if full:
            header += "      Up"
        if stack_w:
            header += "  " + "Stack".ljust(stack_w)
        header += "  "
        yield Segment(_fit(header + "What it is doing", width), _HEADING)
        yield _LINE

        for row in self.rows:
            exited = bool(row.get("exited"))
            key = replay_process_key(row)
            identity = _replay_identity_style(key, exited=exited)

            pid = row.get("pid")
            pid_str = f"{pid:>7}" if pid is not None else "      -"
            name = _proc_name(row)
            prefix = f"{pid_str} {_fit(name, name_w)} "

            cpu = _proc_cpu(row)
            cpu_text = f"{_num(cpu, '.1f'):>6}"

            gpu_text = ""
            vram_text = ""
            shvram_text = ""
            if show_vram:
                gpu_val = _proc_gpu(row)
                vram_val = _proc_vram(row)
                gpu_text = f" {_num(gpu_val, '.0f'):>5}"
                vram_text = f" {_bytes(vram_val):>7}"
                if wide:
                    shvram_text = f" {_bytes(_proc_vram_shared(row)):>7}"

            fields = ""
            if show_krn:
                fields += f" {_num(_first_num(row, 'kernel', 'kernel_pct'), '.1f'):>6}"
            fields += f" {_bytes(_proc_ram(row)):>7}"
            if show_ws:
                fields += f" {_bytes(_first_num(row, 'ws', 'working_set')):>7}"
            if wide:
                fields += f" {_bytes(_first_num(row, 'commit', 'commit_bytes')):>7}"
            fields += (
                f" {_num(_proc_threads(row), '.0f'):>5}"
                f" {_num(_proc_handles(row), '.0f'):>7}"
                f" {_bytes(_proc_io(row)):>7}"
            )
            if show_rw:
                fields += (
                    f" {_bytes(_first_num(row, 'read', 'read_bps')):>7}"
                    f" {_bytes(_first_num(row, 'write', 'write_bps')):>7}"
                )
            if show_prio:
                prio_raw = _first(row, "priority")
                priority = _PRIORITIES.get(prio_raw, str(prio_raw) if isinstance(prio_raw, str) else "-")
                if _first(row, "eco") == "Enabled":
                    priority += "+E"
                fields += f" {priority:>8}"
            if full:
                created_unix = _created_to_unix(key[1])
                if created_unix is not None and self.timestamp is not None:
                    up = dur(max(0, self.timestamp - created_unix))
                else:
                    up = "-"
                fields += f" {up:>7}"

            stack = ""
            if stack_w:
                stack_txt = _proc_stack_text(row) or "-"
                stack = "  " + _fit(stack_txt, stack_w)

            mid_len = len(cpu_text) + len(gpu_text) + len(vram_text) + len(shvram_text) + len(fields)
            available = width - cell_len(prefix) - mid_len - cell_len(stack) - 2
            if available < 2:
                flat = prefix + cpu_text + gpu_text + vram_text + shvram_text + fields + stack
                if exited and width >= 12:
                    flat = "[EXITED] " + flat
                yield Segment(_fit(flat, width), identity)
            else:
                yield Segment(prefix, identity)
                cpu_style = _EXITED_STYLE if exited else (_COLORS[pct_style(cpu)] if cpu else _DIM)
                yield Segment(cpu_text, cpu_style)
                if show_vram:
                    gpu_val = _proc_gpu(row)
                    vram_val = _proc_vram(row)
                    yield Segment(gpu_text, _EXITED_STYLE if exited else (_COLORS[pct_style(gpu_val)] if gpu_val else _DIM))
                    vram_style = (_EXITED_STYLE if exited
                                  else (_COLORS["bold"] if (vram_val or 0) >= 2**30
                                        else (None if (vram_val or 0) >= 64 * MiB else _DIM)))
                    yield Segment(vram_text, vram_style)
                    if wide:
                        sh_val = _proc_vram_shared(row)
                        sh_style = (_EXITED_STYLE if exited
                                    else (_COLORS["bold red"] if (sh_val or 0) >= 2**30
                                          else (_COLORS["yellow"] if (sh_val or 0) >= 256 * MiB else _DIM)))
                        yield Segment(shvram_text, sh_style)
                yield Segment(fields, _EXITED_STYLE if exited else None)
                if stack:
                    yield Segment(stack, _EXITED_STYLE if exited else _STACK)
                desc = _proc_desc(row, detail=self.detail)
                if exited and not desc.startswith("[EXITED]"):
                    desc = f"[EXITED] {desc}".rstrip()
                desc_style = _EXITED_STYLE if exited else _DIM
                if self.detail:
                    chunks = chop_cells(desc, available) or [""]
                    yield Segment("  " + chunks[0], desc_style)
                    cont_style = _replay_identity_style(key, exited=exited, dim=not exited)
                    pad = " " * (width - available)
                    for chunk in chunks[1:]:
                        yield _LINE
                        yield Segment(pad + chunk, cont_style)
                else:
                    yield Segment("  " + _fit(desc, available), desc_style)
            yield _LINE


def _created_to_unix(created):
    """Convert FILETIME integer ticks or Unix seconds to Unix seconds for uptime display."""
    if created is None or isinstance(created, bool):
        return None
    if isinstance(created, int) and created > 116444736000000000:
        return (created - 116444736000000000) / 10_000_000
    val = _finite(created)
    if val is not None and val > 0:
        return val
    return None


# ---------------------------------------------------------------------------
# Section 6: Footer
# ---------------------------------------------------------------------------

def render_replay_footer(state: ReplayViewState, *, desktop: bool = True):
    t = Text()
    jump_key = "Shift+Left/Right" if desktop else "Ctrl+Left/Right"
    items = (
        ("h", "live"),
        ("Left/Right", "step"),
        (jump_key, "10s"),
        ("[/]", "spike"),
        ("m", "anchor"),
        ("z", "zoom"),
        ("s", "sort"),
        ("c", "detail"),
        ("e", "export .sqlite"),
        ("/", "filter"),
        ("q", "quit"),
    )
    for idx, (key, label) in enumerate(items):
        t.append(" " if idx == 0 else "  ")
        t.append(key, style="bold cyan")
        t.append(f" {label}")
    if state.query:
        t.append(f"  | filter: {_clean(state.query)}", style="yellow")
    if state.status_note:
        note = _clean(state.status_note)
        low = note.lower()
        style = "bold green" if any(tok in low for tok in ("exported", "saved", "copied", "done", "ok")) else "bold yellow"
        t.append(f"  | {note}", style=style)
    return t


# ---------------------------------------------------------------------------
# Section 7: Top-Level Entrypoints (render_replay & render_plain_summary)
# ---------------------------------------------------------------------------

def _combine_frame_processes(frame):
    """Merge frame['processes'] and frame['exited'] without mutating caller dicts."""
    if not isinstance(frame, dict):
        return [], 0
    combined = []
    seen = set()
    exited_count = 0
    for row in frame.get("processes") or ():
        if not isinstance(row, dict):
            continue
        key = replay_process_key(row)
        seen.add(key)
        if row.get("exited"):
            exited_count += 1
        combined.append(row)
    for row in frame.get("exited") or ():
        if not isinstance(row, dict):
            continue
        key = replay_process_key(row)
        if key in seen:
            continue
        seen.add(key)
        copy = dict(row)
        copy["exited"] = True
        exited_count += 1
        combined.append(copy)
    return combined, exited_count


def render_replay(state: ReplayViewState, width: int, height: int | None = None, *, desktop: bool = False):
    """Assemble the complete Instant Replay wall as a Rich Group."""
    parts = [
        render_replay_header(state, width),
        render_timeline(state, width),
        render_sensor_diff(state, width),
    ]

    biggest_max = 8 if (desktop or height is None or height >= 46) else 5
    parts.append(render_biggest_changes(state, width, max_rows=biggest_max))

    combined, exited_count = _combine_frame_processes(state.frame)
    diff_scores = _extract_diff_scores(state.diff)
    filtered = filter_replay_processes(combined, state.query)
    ordered = sort_replay_processes(filtered, state.sort, diff_scores=diff_scores)

    if desktop or height is None:
        shown = ordered
    else:
        max_rows = max(4, height - 30)
        shown = ordered[:max_rows]

    proc_header = Text(
        f" Historical processes   {len(shown)} shown   {len(filtered)}/{len(combined)} match   "
        f"sort {state.sort}",
        style="bold",
    )
    if exited_count:
        proc_header.append(f"   {exited_count} exited", style="yellow")
    if state.query:
        proc_header.append(f"   filter '{_clean(state.query)}'", style="cyan")
    proc_header.append("   READ-ONLY", style="dim yellow")
    parts.append(proc_header)

    if shown:
        has_gpu = _frame_has_gpu(state.frame, state.diff, shown)
        frame_ts = _entry_ts(state.frame)
        if frame_ts is None:
            frame_ts = _entry_ts(_cursor_entry(state))
        parts.append(ReplayProcessTable(shown, detail=state.detail, timestamp=frame_ts, has_gpu=has_gpu))
    else:
        msg = (" No matching historical processes for current filter."
               if state.query else " No historical processes in this frame.")
        parts.append(Text(msg, style="dim"))

    parts.append(render_replay_footer(state, desktop=desktop))
    return Group(*parts)


def _normalize_summary_diffs(top_diffs):
    """Accept a single diff dict, a list of diff dicts, or a list of change dicts."""
    if not top_diffs:
        return []
    if isinstance(top_diffs, dict):
        if "changes" in top_diffs or "top_changes" in top_diffs:
            return [top_diffs]
        return [{"changes": [top_diffs]}]
    items = list(top_diffs)
    if not items:
        return []
    if isinstance(items[0], dict) and ("changes" in items[0] or "top_changes" in items[0]):
        return items
    return [{"changes": items}]


def _resolve_spikes(spikes, timeline):
    """Accept either spike dicts or integer timeline indices (from find_spikes)."""
    resolved = []
    for item in spikes or ():
        if isinstance(item, dict):
            resolved.append(item)
        elif isinstance(item, int) and not isinstance(item, bool) and 0 <= item < len(timeline):
            resolved.append(timeline[item])
    if not resolved and timeline:
        resolved = [e for e in timeline if (_finite(e.get("spike_score")) or 0.0) >= 1.0]
    return resolved


def render_plain_summary(recorder_stats, timeline, spikes, top_diffs, width: int = 160):
    """Render a compact CLI forensic summary for --replay clip.sqlite --plain."""
    stats = recorder_stats if isinstance(recorder_stats, dict) else {}
    tl = list(timeline or ())
    spike_list = _resolve_spikes(spikes, tl)

    # Pick cursor at highest spike (or newest frame) for the timeline panel.
    cursor = len(tl) - 1 if tl else -1
    if tl:
        best_idx = max(range(len(tl)), key=lambda i: (_finite(tl[i].get("spike_score")) or 0.0))
        if (_finite(tl[best_idx].get("spike_score")) or 0.0) >= 1.0:
            cursor = best_idx

    live_ts = _entry_ts(tl[-1]) if tl else _first_num(stats, "newest_ts", "last_ts", "end_ts")
    oldest_ts = _entry_ts(tl[0]) if tl else _first_num(stats, "oldest_ts", "first_ts", "start_ts")
    span = _span_str((live_ts - oldest_ts) if (live_ts is not None and oldest_ts is not None) else 0)

    eff_width = max(20, width - 1)

    # 1) Header
    hdr = Text(no_wrap=True)
    hdr.append(" REPLAY SUMMARY ", style="bold black on magenta")
    host = _clean(_first(stats, "host", "hostname") or "-")
    cpu_lbl = _clean(_first(stats, "cpu_brand", "cpu", "brand") or "")
    gpu_lbl = _clean(_first(stats, "gpu_name", "gpu") or "")
    hw = "  |  ".join(x for x in (host, cpu_lbl, gpu_lbl) if x)
    hdr.append(f"  {hw}", style="bold")
    hdr.append("  READ-ONLY HISTORY", style="bold yellow")
    if hdr.cell_len > eff_width:
        hdr.truncate(eff_width, overflow="ellipsis")

    frames_n = _first_num(stats, "frames", "frame_count", "high_res_frames")
    rollups_n = _first_num(stats, "rollups", "rollup_count", "rollup_frames")
    if frames_n is None:
        frames_n = sum(1 for item in tl if not _is_rollup(item))
    if rollups_n is None:
        rollups_n = sum(1 for item in tl if _is_rollup(item))
    db_bytes = _first_num(stats, "db_bytes", "size_bytes", "bytes", "footprint_bytes")
    mode = _storage_label(stats)

    sub = Text(no_wrap=True)
    if oldest_ts is not None and live_ts is not None:
        sub.append(f" {_clock(oldest_ts)} -> {_clock(live_ts)} ({span})", style="cyan")
    else:
        sub.append(" empty recording", style="dim")
    sub.append(f"  |  {int(frames_n or 0):,} frames + {int(rollups_n or 0):,} rollups", style="dim")
    sub.append(f"  |  {len(spike_list)} spike{'s' if len(spike_list) != 1 else ''}",
               style="bold yellow" if spike_list else "dim")
    if db_bytes is not None:
        sub.append(f"  |  {hb(db_bytes)}", style="dim")
    if mode:
        sub.append(f"  |  {mode}", style="dim")
    if sub.cell_len > eff_width:
        sub.truncate(eff_width, overflow="ellipsis")

    parts = [Group(hdr, sub)]

    # 2) Timeline sparkline overview
    tl_state = ReplayViewState(
        timeline=tl,
        cursor=cursor,
        stats=stats,
        live_ts=live_ts,
        recording_active=False,
    )
    parts.append(render_timeline(tl_state, width))

    # 3) Detected spikes panel
    spike_lines = []
    if spike_list:
        inner = max(20, width - 5)
        has_gpu = any(_first_num(s, "gpu", "gpu_util", "vram_used", "vram_pct") is not None for s in spike_list)
        shdr = f"{'#':>3}  {'Time':<8} {'Offset':>12}  {'Score':>5}  {'CPU%':>5}"
        if has_gpu:
            shdr += f" {'GPU%':>5} {'VRAM':>7}"
        shdr += f" {'RAM':>7} {'Lat ms':>7}  Reasons"
        spike_lines.append(Text(_fit(shdr, inner), style="bold cyan", no_wrap=True))
        for idx, sp in enumerate(spike_list[:20], 1):
            ts = _entry_ts(sp)
            score = _first_num(sp, "spike_score", "score") or 0.0
            cpu_v = _first_num(sp, "cpu", "cpu_util", "cpu_utility", "utility", "cpu_busy", "busy")
            gpu_v = _first_num(sp, "gpu", "gpu_util", "util_gpu")
            vram_v = _first_num(sp, "vram_used", "vram", "gpu_mem_used")
            ram_v = _first_num(sp, "ram_used", "mem_used", "used")
            ram_pct = _first_num(sp, "ram_pct", "mem_pct")
            lat_v = _first_num(sp, "disk_lat", "disk_lat_ms", "latency_ms", "disk_latency_ms")
            tags = ", ".join(_spike_tags(sp)) or "-"
            ram_cell = _bytes(ram_v) if ram_v is not None else pct(ram_pct, 0)
            row_txt = f"{idx:>3}  {_clock(ts):<8} {_rel_offset(ts, live_ts, False):>12}  {score:>5.1f}  {_num(cpu_v, '.0f', '%'):>5}"
            if has_gpu:
                vram_pct = _first_num(sp, "vram_pct")
                vram_cell = _bytes(vram_v) if vram_v is not None else pct(vram_pct, 0)
                row_txt += f" {_num(gpu_v, '.0f', '%'):>5} {vram_cell:>7}"
            row_txt += f" {ram_cell:>7} {_num(lat_v, '.1f'):>7}  {tags}"
            line_style = "bold red" if score >= 2.0 else "yellow"
            spike_lines.append(Text(_fit(row_txt, inner), style=line_style, no_wrap=True))
    else:
        spike_lines.append(Text("No spikes exceeded threshold in this recording.", style="dim"))

    parts.append(Panel(Group(*spike_lines), title=Text(f"detected spikes ({len(spike_list)})"),
                       title_align="left", box=box.ROUNDED, padding=(0, 1)))

    # 4) Top process changes / diff windows
    diff_windows = _normalize_summary_diffs(top_diffs)
    if not diff_windows:
        parts.append(Panel(Text("No diff windows available.", style="dim"),
                           title=Text("top process changes"), title_align="left",
                           box=box.ROUNDED, padding=(0, 1)))
    else:
        for idx, d in enumerate(diff_windows[:5], 1):
            t1 = _first_num(d, "t1", "before_ts", "from_ts")
            t2 = _first_num(d, "t2", "after_ts", "to_ts")
            changes = list(_first(d, "changes", "top_changes", "processes", default=()) or ())
            spawned_n, exited_n = _diff_counts(d, changes)
            if t1 is not None and t2 is not None:
                win_title = Text(f"top changes #{idx} ({_clock(t1)} -> {_clock(t2)}) | +{spawned_n} spawned  -{exited_n} exited")
            else:
                win_title = Text(f"top process changes | +{spawned_n} spawned  -{exited_n} exited")
            if changes:
                has_gpu = _frame_has_gpu(None, d, changes)
                body = _BiggestChangesTable(changes[:10], has_gpu=has_gpu, detail=False)
            else:
                body = Text("No significant process changes in this window.", style="dim")
            parts.append(Panel(body, title=win_title, title_align="left", box=box.ROUNDED, padding=(0, 1)))

    return Group(*parts)
