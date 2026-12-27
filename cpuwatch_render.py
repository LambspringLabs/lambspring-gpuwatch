"""Rich CPUWatch panels. The process wall emits styled runs directly."""

import datetime
import re
import time
from functools import lru_cache

from rich.cells import cell_len, chop_cells, set_cell_size
from rich.console import Group
from rich.panel import Panel
from rich.segment import Segment
from rich.style import Style
from rich.text import Text

from cpuwatch import process_key
from gpuwatch_shared import describe, dur, hb, pct, pct_style


def _num(value, fmt=",.0f", suffix=""):
    return "-" if value is None else format(value, fmt) + suffix


def _value(value):
    if isinstance(value, bool):
        return "Yes" if value else "No"
    return "-" if value is None else str(value)


def render_header(state):
    p, s = state.snapshot, state.system
    title = Text()
    title.append(" CPUWatch ", style="bold black on cyan")
    title.append(f"  {_value(s.get('host'))}  |  {_value(s.get('brand'))}", style="bold")
    now = datetime.datetime.fromtimestamp(p["timestamp"]).strftime("%H:%M:%S")
    title.append(f"    {now}   tick {p['tick_n']}   {p['sample_ms']:.1f} ms   every {state.interval:g}s", "dim")
    if state.paused:
        title.append("  PAUSED", "bold yellow")
    elif time.time() - p["timestamp"] > max(3, 2 * state.interval):
        title.append(f"  age {time.time() - p['timestamp']:.0f}s", "yellow")
    admin = s.get("admin")
    title.append("  " + ("ADMIN" if admin else "NOT ADMIN" if admin is False else "Elevation -"),
                 "bold green" if admin else "yellow")
    title.append(f"\n {_value(s.get('cores'))}C/{_value(s.get('logical'))}T", "bold")
    if s.get("p_cores") and s.get("e_cores"):
        title.append(f"  {s['p_cores']}P+{s['e_cores']}E", "cyan")
    domains = s.get("l3_domains")
    sockets = s.get("sockets")
    title.append(f"   {_value(sockets)} socket{'s' if sockets != 1 else ''}   {_value(s.get('numa'))} NUMA"
                 f"   {hb(s.get('l3_bytes'), 0)} L3   {_value(domains)} L3 domain{'s' if domains != 1 else ''}")
    if p.get("gpu_error"):
        title.append("   GPUWatch unavailable [1] for details", "yellow")
    if (s.get("network_source") or "").startswith("psutil"):
        title.append("   NIC selection estimated [d]", "yellow")
    if p.get("diagnostic"):
        title.append(f"   Processes via {p['source']} [d] for details", "yellow")
    return title


def _pair(a, b, fmt=".1f", suffix=""):
    if a is None and b is None:
        return "-"
    return f"{_num(a, fmt)} / {_num(b, fmt)}{suffix}"


def _gib(a, b):
    return _pair(*(v / 2**30 if v is not None else None for v in (a, b)), suffix=" GiB")


def _rate(value):
    return hb(value) + "/s" if value is not None else "-"


def _gpu_line(gpu):
    return (f"{pct(gpu.get('util'))}  {_gib(gpu.get('used'), gpu.get('total'))}  "
            f"{_num(gpu.get('temp'), '.0f', ' C')}  {_num(gpu.get('power'), '.0f', ' W')}")


def render_sensors(state, width):
    s = state.system.get
    clock = _num(s("actual_mhz"), ",.0f", " MHz")
    link = s("link_bps")
    columns = [
        ("CPU & CLOCKS", [
            ("Utility", pct(s("utility"), 1), pct_style(s("utility"))),
            ("Busy", pct(s("busy"), 1), pct_style(s("busy"))),
            ("User", pct(s("user"), 1)), ("Kernel", pct(s("kernel"), 1)),
            ("DPC / ISR", _pair(s("dpc"), s("isr"), ".2f", "%")),
            ("Actual", clock, "cyan"), ("Performance", pct(s("performance"), 1)),
            ("Parked", _pair(s("parked"), s("logical"), ".0f")),
            ("CPU package", _num(s("cpu_temp"), ".1f", " C")),
            ("ACPI max", _num(s("acpi_temp"), ".1f", " C")), ("Power plan", _value(s("plan")))]),
        ("SCHEDULER & KERNEL", [
            ("Context/s", _num(s("context_s"))), ("Calls/s", _num(s("calls_s"))),
            ("IRQ/s", _num(s("irq_s"))), ("DPC/s", _num(s("dpc_s"))),
            ("Ready Q", _num(s("queue"))), ("Processes", _num(s("processes")), "bold"),
            ("Threads", _num(s("threads"))), ("Handles", _num(s("handles"))),
            ("Uptime", dur(s("uptime"))), ("Hypervisor", _value(s("hypervisor"))),
            ("VBS", _value(s("vbs")))]),
        ("MEMORY & COMMIT", [
            ("RAM", _gib(s("used"), s("total")), "bold"),
            ("Commit", _gib(s("commit"), s("commit_limit"))), ("Peak", hb(s("commit_peak"))),
            ("Standby", hb(s("standby"))), ("Modified", hb(s("modified"))), ("Free", hb(s("free"))),
            ("NP pool", hb(s("nonpaged"))), ("Paged pool", hb(s("paged"))),
            ("Pg reads/s", _num(s("page_reads_s"))), ("Pages in/s", _num(s("pages_in_s"))),
            ("Pagefile", _gib(s("pagefile_used"), s("pagefile_total")) if s("pagefile_total")
             else pct(s("pagefile_pct"), 1))]),
        ("DISK & NETWORK", [
            ("Read", _rate(s("read_bps"))), ("Write", _rate(s("write_bps"))),
            ("IOPS R/W", _pair(s("read_iops"), s("write_iops"), ",.0f")),
            ("Queue", _num(s("disk_queue"), ".0f")), ("Latency", _num(s("latency_ms"), ".2f", " ms")),
            ("R/W ms", _pair(s("read_ms"), s("write_ms"), ".2f")),
            ("Busiest", f"{s('busiest_disk')}  {pct(s('active_pct'))}" if s("busiest_disk") is not None else "-"),
            ("RX", _rate(s("rx_bps"))), ("TX", _rate(s("tx_bps"))),
            ("Link", _num(link / 1e9, ".3g", " Gb/s") if link is not None else "-")])
    ]
    per_line = 4 if width >= 136 else 2 if width >= 65 else 1
    size = max(1, (width - 4) // per_line)
    lines = []
    for start in range(0, 4, per_line):
        chunk = columns[start:start + per_line]
        line = Text()
        for heading, _ in chunk:
            line.append(_fit(heading, size), "bold cyan")
        lines.append(line)
        for i in range(max(len(items) for _, items in chunk)):
            line = Text()
            for _, items in chunk:
                if i >= len(items):
                    continue
                label, value, *style = items[i]
                line.append(_fit(label, 13), "dim")
                line.append(_fit(value, size - 13), style[0] if style else "")
            lines.append(line)
    if state.snapshot.get("gpu"):
        gpu = Text("GPU          ", style="bold cyan")
        gpu.append(_gpu_line(state.snapshot["gpu"]), style="bold")
        lines.append(gpu)
    return Panel(Group(*lines), title="sensors", title_align="left", padding=(0, 1))


def ram_bar(system, width):
    total = system.get("total")
    bar = Text(" RAM  ", style="bold")
    if not total:
        bar.append("-", "dim")
        return bar
    parts = [("In use", "in_use", "green", "█"), ("Standby", "standby", "cyan", "▓"),
             ("Modified", "modified", "yellow", "▒"), ("Free", "free", "dim", "░")]
    if any(system.get(key) is None for _, key, *_ in parts):
        parts = [("Used", "used", "green", "█"), ("Available", "available", "dim", "░")]
    if any(system.get(key) is None for _, key, *_ in parts):
        bar.append("-", "dim")
        return bar
    cells = max(12, min(85, width - 93))
    current = used = 0
    for _, key, color, glyph in parts:
        used += system[key]
        end = min(cells, round(used / total * cells))
        bar.append(glyph * max(0, end - current), color)
        current = end
    for label, key, color, _ in parts:
        bar.append(f"  {label} {hb(system[key])}", color)
    return bar


def topology_lines(system, width):
    groups = {}
    lps = sorted(system.get("lps", ()), key=lambda lp: (lp["group"], lp["index"]))
    multi = len({lp["group"] for lp in lps}) > 1
    for lp in lps:
        label = lp["label"]
        if multi:
            label = f"g{lp['group']} {label}"
        groups.setdefault(label, []).append(lp)
    if not groups:
        return [Text("Topology unavailable", "dim")]
    pad = max(map(len, groups)) + 2
    room = max(width - pad - 4, 1)
    wide = width >= 180 and any(lp.get("actual_mhz") is not None for lp in lps)
    cols = max(1, room // (11 if wide else 7))
    lines = []
    for label, group in groups.items():
        for offset in range(0, len(group), cols):
            line = Text(f"{label:<{pad}}", style="bold")
            for lp in group[offset:offset + cols]:
                parked, busy, mhz = lp.get("parked"), lp.get("busy"), lp.get("actual_mhz")
                reading = "P" if parked else _num(busy, ".0f")
                clock = (f"@{mhz / 1000:.1f}" if mhz is not None else "@  -") if wide else ""
                line.append(f"{lp['index']:02}:{reading:>3}{clock} ", "dim" if parked else pct_style(busy))
            lines.append(line)
    return lines


_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")


def _fit(text, width):
    if width < 1:
        return ""
    if text.isascii() and len(text) <= width:
        return text.ljust(width)
    if cell_len(text) <= width:
        return set_cell_size(text, width)
    return set_cell_size(text, width - 1) + "…"


def _bytes(n):
    if n is None:
        return "-"
    if n >= 2**40:
        return f"{n / 2**40:.1f}T"
    if n >= 2**30:
        return f"{n / 2**30:.1f}G"
    if n >= 2**20:
        return f"{n / 2**20:.0f}M"
    if n >= 1024:
        return f"{n / 1024:.0f}K"
    return f"{n:.0f}B"


@lru_cache(maxsize=2048)
def _identity_style(key):
    return Style(meta={"gpuwatch_process": key})


_PRIORITIES = {64: "Idle", 0x4000: "Low", 32: "Norm", 0x8000: "Above", 128: "High", 256: "RT"}
_LINE = Segment.line()
_HEADING = Style.parse("bold cyan")
_DIM = Style.parse("dim")
_STACK = Style.parse("cyan")
_COLORS = {name: Style.parse(name) for name in ("green", "yellow", "bold red", "dim")}


class ProcessTable:
    """Fixed-width columns, no per-cell measurement or Rich table layout pass."""

    def __init__(self, rows, detail=False, timestamp=None):
        self.rows = rows
        self.detail = detail
        self.timestamp = time.time() if timestamp is None else timestamp

    def __rich_console__(self, console, options):
        width = options.max_width
        wide = width >= 170
        full = width >= 122
        name_width = 24 if wide else 18 if width >= 95 else 12
        header = f"{'PID':>7} {'Process':<{name_width}}   CPU%   Krn%     Mem"
        if wide:
            header += "      WS  Commit"
        header += "   Thr     Hnd   I/O/s"
        if wide:
            header += "  Read/s Write/s"
        if full:
            header += "   Prio/E      Up"
        if self.detail and width >= 205:
            header += "     Faults  Hard/s"
        stack_width = 23 if wide else 14 if full else 0
        if stack_width:
            header += "  " + "Stack".ljust(stack_width)
        header += "  "
        yield Segment(_fit(header + "What it is doing", width), _HEADING)
        yield _LINE
        for row in self.rows:
            e = row["e"]
            identity = _identity_style(process_key(row))
            name = _CONTROL.sub(" ", e.get("name") or "-")
            prefix = f"{row['pid']:>7} {_fit(name, name_width)} "
            cpu = row.get("cpu")
            cpu_text = f"{_num(cpu, '.1f'):>6}"
            fields = f" {_num(row.get('kernel'), '.1f'):>6} {_bytes(row.get('mem')):>7}"
            if wide:
                fields += f" {_bytes(row.get('ws')):>7} {_bytes(row.get('commit')):>7}"
            fields += (f" {_num(row.get('threads'), '.0f'):>5} {_num(row.get('handles'), '.0f'):>7}"
                       f" {_bytes(row.get('io')):>7}")
            if wide:
                fields += f" {_bytes(row.get('read')):>7} {_bytes(row.get('write')):>7}"
            if full:
                priority = _PRIORITIES.get(row.get("priority"), "-")
                if row.get("eco") == "Enabled":
                    priority += "+E"
                created = e.get("created")
                up = dur(max(0, self.timestamp - created)) if created else "-"
                fields += f" {priority:>8} {up:>7}"
            if self.detail and width >= 205:
                fields += f" {_num(row.get('faults'), '.0f'):>10} {_num(row.get('hard'), '.1f'):>7}"
            stack = ""
            if stack_width:
                stack = "  " + _fit(",".join(e.get("stack") or ()) or "-", stack_width)
            available = width - cell_len(prefix) - len(cpu_text) - len(fields) - cell_len(stack) - 2
            if available < 2:
                yield Segment(_fit(prefix + cpu_text + fields + stack, width), identity)
            else:
                yield Segment(prefix, identity)
                yield Segment(cpu_text, _COLORS[pct_style(cpu)] if cpu else _DIM)
                yield Segment(fields)
                if stack:
                    yield Segment(stack, _STACK)
                desc = e.get("detail_description" if self.detail else "description")
                if desc is None:
                    desc = describe(e, detail=self.detail)
                desc = _CONTROL.sub(" ", desc)
                if self.detail:
                    chunks = chop_cells(desc, available) or [""]
                    yield Segment("  " + chunks[0], _DIM)
                    for chunk in chunks[1:]:
                        yield _LINE
                        yield Segment(" " * (width - available) + chunk, identity)
                else:
                    yield Segment("  " + _fit(desc, available), _DIM)
            yield _LINE


def unavailable(reason):
    text = Text("\n NVIDIA monitoring unavailable\n\n", "bold yellow")
    text.append(f" {reason}\n\n", style="")
    text.append(" Press r to retry  /  Press 2 for CPUWatch\n", style="bold cyan")
    return Panel(text, title=Text("[1] GPUWatch"), title_align="left")


def raw_sensors(state):
    p = state.snapshot
    lines = [f"Processes: {p['source']}  |  {len(p['rows'])} rows  |  collection {p['sample_ms']:.2f} ms"]
    if p.get("diagnostic"):
        lines.append(p["diagnostic"])
    lines.extend(state.system.get("raw") or ("Waiting for a raw sample...",))
    lines.extend(state.system.get("diagnostics") or ())
    return Panel(Text("\n".join(lines)), title=Text("CPUWatch raw sensors [d]"), title_align="left")


def render(state, width, height=None, *, desktop=False):
    parts = [render_header(state)]
    if not state.raw or desktop:
        topology = topology_lines(state.system, width)
        parts.extend([render_sensors(state, width), ram_bar(state.system, width),
                      Panel(Group(*topology), title="logical processors | busy % | P parked",
                            title_align="left", padding=(0, 1))])
        max_rows = len(state.rows) if height is None else max(4, height - 23 - len(topology))
        shown = state.rows[:max_rows]
        title = Text(f" Processes   {len(shown)} shown   {state.matched}/{state.total} match   "
                     f"sort {state.sort}   {'all rows' if state.show_all else 'idle rows hidden'}", "bold")
        if state.incomplete:
            title.append(f"   {state.incomplete} command lines pending or inaccessible", "dim")
        parts.extend([title, ProcessTable(shown, state.detail, state.snapshot["timestamp"])])
    if state.raw:
        parts.append(raw_sensors(state))
    parts.append(Text(" [1] GPUWatch   [2] CPUWatch   Tab switch   h replay   s sort   a idle   c detail   d raw   "
                      "p pause   +/- interval   r retry   q quit", "cyan"))
    return Group(*parts)
