"""A native, updating text wall using the same Rich panels as the terminal."""
import ctypes
from contextlib import contextmanager
import datetime
from difflib import SequenceMatcher
import io
import os
from pathlib import Path
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import filedialog, font, messagebox, ttk

import cpuwatch
import cpuwatch_render
import gpuwatch_actions as actions
import gpuwatch_history
import gpuwatch_replay_render
from cpuwatch import process_key
from gpuwatch_runtime import DashboardCoordinator, DashboardWorker, View, make_state
from gpuwatch_actions import ProcessActionError, end_process, capture_application, end_application
from gpuwatch_shared import hb


BG = "#0c0c0c"
FG = "#cccccc"
MUTED = "#808080"


class OverflowScrollbar(ttk.Scrollbar):
    """Reserve space only when the text actually extends beyond its viewport."""
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.shown = False

    def set(self, first, last):
        needed = float(first) > 0.000001 or float(last) < 0.999999
        if needed != self.shown:
            if needed:
                self.grid()
            else:
                self.grid_remove()
            self.shown = needed
        super().set(first, last)


def dark_caption(window):
    """Style this window's native caption without changing system theme settings."""
    if os.name != "nt":
        return False
    try:
        user = ctypes.WinDLL("user32", use_last_error=True)
        user.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        user.GetAncestor.restype = ctypes.c_void_p
        hwnd = user.GetAncestor(window.winfo_id(), 2)  # GA_ROOT: Tk's native outer frame.
        if not hwnd:
            return False
        dwm = ctypes.WinDLL("dwmapi", use_last_error=True)
        dwm.DwmSetWindowAttribute.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
        dwm.DwmSetWindowAttribute.restype = ctypes.c_long
        configured = False
        for attribute, color in ((20, 1), (34, 0x242424), (35, 0x0c0c0c), (36, 0xcccccc)):
            value = ctypes.c_uint(color)
            if dwm.DwmSetWindowAttribute(hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value)) == 0:
                configured = True
        return configured
    except (AttributeError, OSError, tk.TclError):
        return False


@contextmanager
def hold_redraw(widget):
    """Keep the previous Windows frame visible while applying a batch of edits."""
    native = None
    if os.name == "nt":
        try:
            user = ctypes.WinDLL("user32", use_last_error=True)
            user.IsWindowVisible.argtypes = [ctypes.c_void_p]
            user.IsWindowVisible.restype = ctypes.c_int
            user.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_size_t, ctypes.c_ssize_t]
            user.SendMessageW.restype = ctypes.c_ssize_t
            user.RedrawWindow.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint]
            user.RedrawWindow.restype = ctypes.c_int
            hwnd = widget.winfo_id()
            # Re-enabling redraw on a hidden window can make it visible.
            if user.IsWindowVisible(hwnd):
                user.SendMessageW(hwnd, 0x000B, 0, 0)  # WM_SETREDRAW
                native = user, hwnd
        except (AttributeError, OSError, tk.TclError):
            pass
    try:
        yield
    finally:
        if native is not None:
            user, hwnd = native
            user.SendMessageW(hwnd, 0x000B, 1, 0)
            # Invalidate the completed client frame without erasing its background.
            user.RedrawWindow(hwnd, None, None, 0x0001)  # RDW_INVALIDATE


def map_process_lines(lines, rows):
    """Use Rich row metadata, never visible PID-like text, to identify action targets."""
    known = {process_key(row) for row in rows}
    result = {}
    for number, segments in enumerate(lines, 1):
        for segment in segments:
            if segment.style is None:
                continue
            identity = segment.style.meta.get("gpuwatch_process")
            if identity is not None and tuple(identity) in known:
                result[number] = tuple(identity)
                break
    return result


def render_wall(backend, packet, width, sort, show_all, detail, all_sensors, interval, paused, query=""):
    console = backend.Console(file=io.StringIO(), width=width, height=10000,
                              color_system="truecolor", force_terminal=True)
    if packet.get("tab") == "cpu":
        state = cpuwatch.CpuState(packet, sort, show_all, detail, all_sensors, interval, paused, query)
        lines = console.render_lines(cpuwatch_render.render(state, width, desktop=True), console.options, pad=True)
        return lines, map_process_lines(lines, state.rows)
    state = make_state(packet, sort, show_all, detail, interval, paused, query)
    parts = [backend.render_header(state.gpu.static, state.sample, state),
             backend.render_sensors(state), backend.render_memory(state, width),
             backend.render_procs(state, width, len(state.rows))]
    models = backend.render_ai(state)
    if models is not None:
        parts.append(models)
    if all_sensors:
        parts.append(backend.render_all_sensors(state))
    parts.append(backend.render_footer(state))
    lines = console.render_lines(backend.Group(*parts), console.options, pad=True)
    return lines, map_process_lines(lines, state.rows)


def render_replay_wall(backend, replay_state, width, replay_rows=None):
    console = backend.Console(file=io.StringIO(), width=width, height=10000,
                              color_system="truecolor", force_terminal=True)
    lines = console.render_lines(
        gpuwatch_replay_render.render_replay(replay_state, width, desktop=True),
        console.options,
        pad=True,
    )
    return lines, gpuwatch_replay_render.map_replay_lines(lines, replay_rows)


def _format_span_short(seconds):
    if seconds is None or seconds < 0:
        return "0s"
    total = int(round(seconds))
    if total < 60:
        return f"{total}s"
    if total < 3600:
        return f"{total // 60}m"
    hours, rem = divmod(total, 3600)
    return f"{hours}h{rem // 60:02d}m"


def _format_size_short(size_bytes):
    if size_bytes is None:
        return "0K"
    if size_bytes >= 1024 ** 3:
        return f"{size_bytes / (1024 ** 3):.1f}G"
    if size_bytes >= 1024 ** 2:
        return f"{size_bytes / (1024 ** 2):.1f}M"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.0f}K"
    return f"{int(size_bytes)}B"


def _format_timestamp(ts):
    if ts is None:
        return "-"
    try:
        return datetime.datetime.fromtimestamp(float(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, TypeError, ValueError):
        return str(ts)


def _fmt_opt(value, fmt=".1f", suffix=""):
    if value is None:
        return "-"
    try:
        return format(value, fmt) + suffix
    except (TypeError, ValueError):
        return str(value)


def _fmt_bytes_opt(value):
    return "-" if value is None else hb(value)


def _fmt_rate_opt(value):
    return "-" if value is None else f"{hb(value)}/s"


def format_archived_process_details(row, frame=None):
    """Build read-only display sections for an archived process snapshot popup."""
    frame = frame if isinstance(frame, dict) else {}
    tier = frame.get("tier")
    tier_label = "10s ROLLUP" if tier == "10s" else ("1s HIGH-RES" if tier == "1s" else "-")
    if row.get("exited") or row.get("status") == "exited":
        state_label = "Exited"
    elif row.get("spawned") or row.get("status") == "spawned":
        state_label = "Spawned"
    else:
        state_label = "Running"
    stack = row.get("stack")
    if isinstance(stack, (list, tuple)):
        stack_str = ", ".join(str(item) for item in stack if item) or "-"
    else:
        stack_str = str(stack) if stack else "-"
    cmdline = row.get("cmdline")
    if isinstance(cmdline, (list, tuple)):
        cmdline_str = " ".join(str(part) for part in cmdline) or "-"
    else:
        cmdline_str = str(cmdline) if cmdline else "-"
    return {
        "Archived Process Snapshot (Read-Only)": {
            "Frame timestamp": _format_timestamp(frame.get("ts")),
            "Frame tier": tier_label,
            "Source tab": str(frame.get("tab") or "-").upper(),
            "State": state_label,
        },
        "Identity": {
            "PID": str(row.get("pid") if row.get("pid") is not None else "-"),
            "Name": str(row.get("name") or "-"),
            "Created time": _format_timestamp(row.get("created")),
            "Executable": str(row.get("exe") or "-"),
            "Command line": cmdline_str,
            "Stack": stack_str,
            "Description": str(row.get("description") or "-"),
        },
        "CPU & Memory": {
            "CPU%": _fmt_opt(row.get("cpu"), ".1f", "%"),
            "Kernel%": _fmt_opt(row.get("kernel"), ".1f", "%"),
            "Private Mem": _fmt_bytes_opt(row.get("mem")),
            "Working Set": _fmt_bytes_opt(row.get("ws")),
            "Commit": _fmt_bytes_opt(row.get("commit")),
            "Threads": _fmt_opt(row.get("threads"), ",.0f"),
            "Handles": _fmt_opt(row.get("handles"), ",.0f"),
        },
        "I/O & Faults": {
            "I/O Rate": _fmt_rate_opt(row.get("io")),
            "Read Rate": _fmt_rate_opt(row.get("read")),
            "Write Rate": _fmt_rate_opt(row.get("write")),
            "Hard Faults/s": _fmt_opt(row.get("hard"), ".1f"),
        },
        "GPU & VRAM": {
            "VRAM Local": _fmt_bytes_opt(row.get("vram_local") if row.get("vram_local") is not None else row.get("vram")),
            "VRAM Dedicated": _fmt_bytes_opt(row.get("vram_ded")),
            "VRAM Shared": _fmt_bytes_opt(row.get("vram_shared")),
            "GPU%": _fmt_opt(row.get("gpu"), ".1f", "%"),
            "3D%": _fmt_opt(row.get("gpu_3d"), ".1f", "%"),
            "Compute%": _fmt_opt(row.get("gpu_compute"), ".1f", "%"),
            "Copy%": _fmt_opt(row.get("gpu_copy"), ".1f", "%"),
            "SM%": _fmt_opt(row.get("gpu_sm"), ".1f", "%"),
        },
    }


def _build_replay_rows_map(frame, diff=None, before_frame=None):
    rows_by_key = {}
    if isinstance(frame, dict):
        for item in frame.get("processes") or ():
            if isinstance(item, dict):
                rows_by_key[gpuwatch_replay_render.replay_process_key(item)] = item
        for item in frame.get("exited") or ():
            if isinstance(item, dict):
                key = gpuwatch_replay_render.replay_process_key(item)
                if key not in rows_by_key:
                    copy = dict(item)
                    copy["exited"] = True
                    rows_by_key[key] = copy
    before_by_key = {}
    if isinstance(before_frame, dict):
        for group_key in ("processes", "exited"):
            for item in before_frame.get(group_key) or ():
                if isinstance(item, dict):
                    before_by_key[gpuwatch_replay_render.replay_process_key(item)] = item
    if isinstance(diff, dict):
        for change in diff.get("changes") or ():
            if not isinstance(change, dict):
                continue
            key = gpuwatch_replay_render.replay_process_key(change)
            if key not in rows_by_key:
                base = before_by_key.get(key)
                if base is not None:
                    copy = dict(base)
                    if change.get("status") == "exited":
                        copy["exited"] = True
                    rows_by_key[key] = copy
                else:
                    rows_by_key[key] = change
    return list(rows_by_key.values()), rows_by_key


def _locate_timeline_entry(timeline, prev_entry):
    if not timeline or prev_entry is None:
        return -1
    target_key = (prev_entry.get("id"), prev_entry.get("tier"), prev_entry.get("tab"))
    for idx, entry in enumerate(timeline):
        if (entry.get("id"), entry.get("tier"), entry.get("tab")) == target_key:
            return idx
    prev_ts = prev_entry.get("ts")
    if prev_ts is None:
        return len(timeline) - 1
    return min(range(len(timeline)), key=lambda idx: abs((timeline[idx].get("ts") or 0.0) - prev_ts))


def _diff_frames_for_recorder(recorder, before_frame, after_frame):
    if (
        recorder is not None
        and before_frame is not None
        and after_frame is not None
        and before_frame.get("tier") == "1s"
        and after_frame.get("tier") == "1s"
        and before_frame.get("tab") == after_frame.get("tab")
        and before_frame.get("id") is not None
        and after_frame.get("id") is not None
        and before_frame["id"] < after_frame["id"]
        and hasattr(recorder, "exited_between")
    ):
        exited_ids = recorder.exited_between(before_frame["id"], after_frame["id"], after_frame["tab"])
        if isinstance(exited_ids, (set, frozenset, list, tuple)):
            return gpuwatch_history.diff_frames(before_frame, after_frame, exited_ids=exited_ids)
    return gpuwatch_history.diff_frames(before_frame, after_frame)


class ActionQueue:
    """One serial background executor. Only the main loop consumes callbacks."""

    def __init__(self):
        self.jobs = queue.Queue(maxsize=16)
        self.results = queue.SimpleQueue()
        self.stopped = threading.Event()
        self.thread = threading.Thread(target=self._run, name="gpuwatch-actions", daemon=True)
        self.thread.start()

    def _run(self):
        while not self.stopped.is_set():
            try:
                work, callback = self.jobs.get(timeout=0.3)
            except queue.Empty:
                continue
            if self.stopped.is_set():
                return
            try:
                value = work()
            except Exception as exc:
                self.results.put((callback, None, str(exc)))
            else:
                self.results.put((callback, value, None))

    def submit(self, work, callback):
        if self.stopped.is_set():
            return
        try:
            self.jobs.put_nowait((work, callback))
        except queue.Full:
            callback(None, "Too many pending actions. Try again in a moment.")

    def poll(self):
        while not self.stopped.is_set():
            try:
                callback, value, error = self.results.get_nowait()
            except queue.Empty:
                break
            callback(value, error)

    def close(self):
        self.stopped.set()


class DataWall:
    actions = None
    replay_mode = False
    replay_only = False
    replay_tab_button = None
    replay_bar = None
    replay_menu = None
    replay_zoom = "all"
    replay_sort = "impact"
    replay_detail = False
    replay_cursor = -1
    replay_anchor = None
    replay_timeline = ()
    replay_frame = None
    replay_before_frame = None
    replay_diff = None
    replay_selected_key = None
    replay_line_map = None
    replay_rows_by_key = None
    replay_status_note = ""
    replay_query = ""
    _indicator_last_ts = 0.0
    _indicator_last_text = None
    _indicator_last_state = None

    def __init__(self, root, backend, args):
        self.root, self.backend, self.args = root, backend, args
        self.snapshot = None
        self.actions = ActionQueue()
        self.views = {"gpu": View("vram", detail=args.detail), "cpu": View("cpu", detail=args.detail)}
        self.active = "cpu" if args.tab == "cpu" else "gpu"
        self.frames = 0
        self.search_job = None
        self.restore_scroll = None
        self.menu_request = 0
        self.last_error = None
        self.closing = False
        self.paused = False
        self.interval = args.interval
        self.sort = self.views[self.active].sort
        self.show_all = True
        self.detail = args.detail
        self.all_sensors = False
        self.selected_key = None
        self.rows_by_key = {}
        self.line_map = {}
        self.styles = {}
        self.frame_lines = None
        self.resize_job = None

        record_arg = getattr(args, "record", None)
        replay_arg = getattr(args, "replay", None)
        history_minutes = getattr(args, "history_minutes", 30.0)
        rollup_hours = getattr(args, "rollup_hours", 6.0)
        record_path = None
        if record_arg is not None:
            record_path = gpuwatch_history.default_record_path() if record_arg == "" else record_arg

        self.replay_mode = False
        self.replay_only = bool(replay_arg)
        self.replay_zoom = "all"
        self.replay_sort = "impact"
        self.replay_detail = bool(args.detail)
        self.replay_cursor = -1
        self.replay_anchor = None
        self.replay_timeline = []
        self.replay_frame = None
        self.replay_before_frame = None
        self.replay_diff = None
        self.replay_selected_key = None
        self.replay_line_map = {}
        self.replay_rows_by_key = {}
        self.replay_status_note = ""
        self.replay_query = ""
        self._indicator_last_ts = 0.0
        self._indicator_last_text = None
        self._indicator_last_state = None

        root.title("gpuwatch | live data")
        root.configure(bg=BG)
        root.after_idle(lambda: dark_caption(root))
        root.geometry(f"{min(1740, root.winfo_screenwidth() - 50)}x{min(1000, root.winfo_screenheight() - 80)}")
        root.minsize(650, 380)
        try:
            icon = Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / "gpuwatch.ico"
            root.iconbitmap(str(icon))
        except tk.TclError:
            pass
        self.normal_font = font.Font(family="Consolas", size=9)
        self.bold_font = font.Font(family="Consolas", size=9, weight="bold")
        root.rowconfigure(1, weight=1)
        tabs = tk.Frame(root, bg="#14181c")
        tabs.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.tab_buttons = {}
        for name in self.views:
            button = tk.Button(tabs, font=self.bold_font, relief="flat", borderwidth=0,
                               takefocus=False, padx=16, pady=5, activebackground="#19344a",
                               activeforeground="white", command=lambda t=name: self.select_tab(t))
            button.pack(side="left")
            self.tab_buttons[name] = button
        self.replay_tab_button = tk.Button(
            tabs, text="[h] Replay", font=self.bold_font, relief="flat", borderwidth=0,
            takefocus=False, padx=16, pady=5, activebackground="#3b1d3d",
            activeforeground="#ff9ef0", command=self.toggle_replay,
        )
        self.replay_tab_button.pack(side="left")
        self.indicator = tk.Label(tabs, font=self.normal_font, bg="#14181c", fg=FG, padx=10)
        self.indicator.pack(side="right")
        root.columnconfigure(0, weight=1)
        self.text = tk.Text(root, bg=BG, fg=FG, font=self.normal_font, wrap="none",
                            borderwidth=0, highlightthickness=0, padx=4, pady=3,
                            selectbackground="#264f78", selectforeground="#ffffff",
                            insertwidth=0, state="disabled", cursor="arrow", takefocus=True)
        self.text.grid(row=1, column=0, sticky="nsew")
        style = ttk.Style(root)
        style.theme_use("clam")
        for direction in ("Vertical", "Horizontal"):
            name = f"Gpuwatch.{direction}.TScrollbar"
            style.configure(name, background="#303030", troughcolor=BG, bordercolor=BG,
                            lightcolor="#303030", darkcolor="#303030", arrowcolor=FG,
                            arrowsize=11, borderwidth=0)
            style.map(name, background=[("pressed", "#606060"), ("active", "#505050")])
        vertical = OverflowScrollbar(root, orient="vertical", command=self.text.yview,
                                     style="Gpuwatch.Vertical.TScrollbar")
        vertical.grid(row=1, column=1, sticky="ns")
        vertical.grid_remove()
        horizontal = OverflowScrollbar(root, orient="horizontal", command=self.text.xview,
                                       style="Gpuwatch.Horizontal.TScrollbar")
        horizontal.grid(row=2, column=0, sticky="ew")
        horizontal.grid_remove()
        self.text.configure(yscrollcommand=vertical.set, xscrollcommand=horizontal.set)
        self.text.tag_configure("process_selection", background="#19344a")
        self.text.bind("<Button-1>", self.select_at)
        self.text.bind("<Button-3>", self.context_menu)
        self.text.bind("<Double-Button-1>", self.show_details)
        self.text.bind("<Configure>", self.resized)
        self.menu = tk.Menu(root, tearoff=0, bg=BG, fg=FG,
                            activebackground="#264f78", activeforeground="white")
        self.menu.add_command(label="Process details...", command=self.show_details)
        self.menu.add_command(label="Copy command line", command=self.copy_command)
        self.menu.add_command(label="Open file location", command=self.open_location)
        self.menu.add_separator()
        priority = tk.Menu(self.menu, tearoff=0, bg=BG, fg=FG, activebackground="#264f78",
                           activeforeground="white")
        for label in actions.PRIORITY_CLASSES:
            priority.add_command(label=label, command=lambda name=label: self.set_priority(name))
        self.menu.add_cascade(label="Set priority", menu=priority)
        self.menu.add_command(label="Efficiency Mode (EcoQoS)", command=self.toggle_eco)
        self.menu.add_separator()
        self.menu.add_command(label="End process...", command=self.end_selected)
        self.menu.add_command(label="End application...", command=self.end_selected_application)

        self.replay_menu = tk.Menu(root, tearoff=0, bg=BG, fg=FG,
                                   activebackground="#3b1d3d", activeforeground="#ff9ef0")
        self.replay_menu.add_command(label="Archived details...", command=self.show_replay_details)
        self.replay_menu.add_command(label="Copy command line", command=self.copy_replay_command)

        self.replay_bar = tk.Frame(root, bg="#1d1221")
        self.replay_bar.grid(row=3, column=0, columnspan=2, sticky="ew")
        for label, key in (("[<-] step", "Left"), ("[->] step", "Right"),
                           ("[[] prev spike", "["), ("[]] next spike", "]"),
                           ("[m] anchor", "m"), ("[z] zoom", "z"),
                           ("[e] export .sqlite", "e"), ("[h] back to live", "h")):
            tk.Button(self.replay_bar, text=label, command=lambda k=key: self.handle_key(k),
                      font=self.normal_font, bg="#1d1221", fg="#ff9ef0", activebackground="#3b1d3d",
                      activeforeground="white", relief="flat", borderwidth=0, padx=6, pady=2,
                      takefocus=False).pack(side="left")
        self.replay_bar.grid_remove()

        controls = tk.Frame(root, bg=BG)
        controls.grid(row=4, column=0, columnspan=2, sticky="ew")
        self.search_var = tk.StringVar(master=root)
        self.search = tk.Entry(controls, textvariable=self.search_var, width=25, bg="#1b232b", fg=FG,
                               insertbackground="white", relief="flat", font=self.normal_font,
                               highlightthickness=1, highlightbackground="#303840", highlightcolor="#42bde6")
        self.search.pack(side="right", padx=5, pady=2)
        tk.Label(controls, text="[/] filter", bg=BG, fg=FG, font=self.normal_font).pack(side="right")
        self.search_var.trace_add("write", self.search_changed)
        self.search.bind("<Return>", self.finish_search)
        self.search.bind("<Escape>", self.clear_search)
        self.search.bind("<Tab>", self.finish_search)
        self.search.bind("<Shift-Tab>", self.finish_search)
        self.text.bind("<Tab>", self.switch_key)
        self.text.bind("<Shift-Tab>", self.switch_key)
        for seq, action in (("<Left>", "Left"), ("<Right>", "Right"),
                            ("<Shift-Left>", "Shift-Left"), ("<Shift-Right>", "Shift-Right"),
                            ("<Home>", "Home"), ("<End>", "End")):
            self.text.bind(seq, lambda _e, k=action: self._replay_nav_event(k))
        for label, key in (("[p] pause", "p"), ("[s] sort", "s"), ("[a] idle rows", "a"),
                           ("[c] detail", "c"), ("[d] raw sensors", "d"),
                           ("[-] faster", "-"), ("[+] slower", "+"), ("[r] retry", "r"),
                           ("[h] replay", "h")):
            tk.Button(controls, text=label, command=lambda k=key: self.handle_key(k),
                      font=self.normal_font, bg=BG, fg=FG, activebackground="#262626",
                      activeforeground="white", relief="flat", borderwidth=0, padx=5, pady=1,
                      takefocus=False).pack(side="left")
        self.status = tk.Label(controls, text="Right-click a process for actions", bg=BG, fg=MUTED,
                               font=self.normal_font, anchor="e")
        self.status.pack(side="right", padx=6)
        root.bind("<Key>", self.key_event)
        root.protocol("WM_DELETE_WINDOW", self.close)
        self.worker = DashboardCoordinator(
            backend, args.gpu, self.interval, args.tab, fallback=True,
            record_path=record_path,
            high_res_seconds=history_minutes * 60.0,
            rollup_seconds=rollup_hours * 3600.0,
            replay_path=replay_arg,
        )
        try:
            if self.replay_only:
                root.title(f"gpuwatch | replay | {Path(replay_arg).name}")
                self.enter_replay()
            else:
                self.update_tabs()
                self.write_message("Starting sensors...", FG)
            self._update_indicator(force=True)
            root.after(50, self.poll)
            self.text.focus_set()
        except Exception:
            self.actions.close()
            self.worker.close(wait=True)
            raise

    def _recorder(self):
        return getattr(self.worker, "recorder", None)

    def _history_stats(self):
        fn = getattr(self.worker, "history_stats", None)
        if not callable(fn):
            return {}
        try:
            stats = fn()
        except Exception:
            return {}
        return stats if isinstance(stats, dict) else {}

    def _indicator_text(self):
        stats = self._history_stats()
        rec_tag = ""
        if stats:
            mode = stats.get("mode")
            span = _format_span_short(stats.get("span_seconds"))
            size = _format_size_short(stats.get("db_bytes"))
            if mode == "clip":
                rec_tag = f"CLIP {span} ({size})"
            elif mode == "wal":
                rec_tag = f"WAL {span} ({size})"
            elif mode == "memory" or stats.get("frames") or stats.get("rollups"):
                rec_tag = f"REC {span} ({size})"
        if self.replay_only:
            return rec_tag or "CLIP (read-only)"
        state = "PAUSED" if self.paused else "LIVE"
        if self.snapshot and not self.paused:
            age = time.time() - self.snapshot["timestamp"]
            if age > max(3, 2 * self.interval):
                state = f"STALE  {age:.0f}s"
        if rec_tag:
            return f"{state}  {self.interval:g}s  {rec_tag}"
        return f"{state}    {self.interval:g}s"

    def _update_indicator(self, *, force=False):
        indicator = getattr(self, "indicator", None)
        if indicator is None:
            return
        now = time.monotonic()
        state_key = (self.paused, self.replay_mode, self.replay_only, self.interval)
        if (
            not force
            and state_key == self._indicator_last_state
            and (now - self._indicator_last_ts) < 1.0
        ):
            return
        text = self._indicator_text()
        self._indicator_last_ts = now
        self._indicator_last_state = state_key
        if text != self._indicator_last_text:
            self._indicator_last_text = text
            indicator.configure(text=text)

    def update_tabs(self):
        for tab, button in self.tab_buttons.items():
            selected = (not self.replay_mode) and (tab == self.active)
            label = "[1] GPUWatch" if tab == "gpu" else "[2] CPUWatch"
            if tab in self.worker.errors:
                label += "  ● unavailable"
            fg = "#666666" if self.replay_only else ("#ffbe6b" if tab in self.worker.errors else "#63e3ff" if selected else FG)
            button.configure(text=label, bg="#19344a" if selected else "#14181c", fg=fg)
        if self.replay_tab_button is not None:
            r_label = "[h] Replay  ● clip" if self.replay_only else "[h] Replay"
            self.replay_tab_button.configure(
                text=r_label,
                bg="#3b1d3d" if self.replay_mode else "#14181c",
                fg="#ff9ef0" if self.replay_mode else FG,
            )

    def _load_replay_cursor(self):
        recorder = self._recorder()
        tl = self.replay_timeline or []
        if recorder is None or not tl or self.replay_cursor < 0 or self.replay_cursor >= len(tl):
            self.replay_frame = None
            self.replay_before_frame = None
            self.replay_diff = None
            return
        cur = tl[self.replay_cursor]
        self.replay_frame = recorder.get_frame(cur["id"], tier=cur["tier"], tab=cur["tab"])
        before_entry = None
        if self.replay_anchor is not None and 0 <= self.replay_anchor < len(tl):
            before_entry = tl[self.replay_anchor]
        else:
            before_entry = gpuwatch_history.find_baseline_entry(tl, self.replay_cursor, window_seconds=10.0)
        if before_entry is not None:
            if (before_entry.get("id"), before_entry.get("tier"), before_entry.get("tab")) == (
                cur.get("id"), cur.get("tier"), cur.get("tab")
            ):
                self.replay_before_frame = self.replay_frame
            else:
                self.replay_before_frame = recorder.get_frame(
                    before_entry["id"], tier=before_entry["tier"], tab=before_entry["tab"]
                )
            self.replay_diff = _diff_frames_for_recorder(recorder, self.replay_before_frame, self.replay_frame)
        else:
            self.replay_before_frame = None
            self.replay_diff = None

    def _refresh_replay_timeline(self, *, jump_to_newest=False):
        recorder = self._recorder()
        if recorder is None:
            self.replay_timeline = []
            self.replay_cursor = -1
            self.replay_anchor = None
            self.replay_frame = None
            self.replay_before_frame = None
            self.replay_diff = None
            return
        prev_tl = self.replay_timeline or []
        prev_entry = prev_tl[self.replay_cursor] if 0 <= self.replay_cursor < len(prev_tl) else None
        prev_anchor = (prev_tl[self.replay_anchor]
                       if self.replay_anchor is not None and 0 <= self.replay_anchor < len(prev_tl)
                       else None)
        new_tl = recorder.timeline(zoom=self.replay_zoom)
        self.replay_timeline = new_tl
        if not new_tl:
            self.replay_cursor = -1
            self.replay_anchor = None
            self.replay_frame = None
            self.replay_before_frame = None
            self.replay_diff = None
            return
        if jump_to_newest or prev_entry is None:
            self.replay_cursor = len(new_tl) - 1
            if jump_to_newest:
                self.replay_anchor = None
            self._load_replay_cursor()
            return
        new_cursor = _locate_timeline_entry(new_tl, prev_entry)
        new_anchor = _locate_timeline_entry(new_tl, prev_anchor) if prev_anchor is not None else None
        if new_anchor is not None and new_anchor < 0:
            new_anchor = None
        same_cur = (
            self.replay_frame is not None
            and 0 <= new_cursor < len(new_tl)
            and (new_tl[new_cursor].get("id"), new_tl[new_cursor].get("tier"), new_tl[new_cursor].get("tab"))
            == (prev_entry.get("id"), prev_entry.get("tier"), prev_entry.get("tab"))
        )
        same_anchor = (
            (prev_anchor is None and new_anchor is None)
            or (
                prev_anchor is not None
                and new_anchor is not None
                and (new_tl[new_anchor].get("id"), new_tl[new_anchor].get("tier"), new_tl[new_anchor].get("tab"))
                == (prev_anchor.get("id"), prev_anchor.get("tier"), prev_anchor.get("tab"))
            )
        )
        self.replay_cursor = new_cursor
        self.replay_anchor = new_anchor
        if not (same_cur and same_anchor):
            self._load_replay_cursor()

    def toggle_replay(self):
        if self.replay_mode:
            if self.replay_only:
                self.replay_status_note = "Viewing saved clip (read-only)"
                self.status.config(text=self.replay_status_note)
                self.redraw()
                return
            self.exit_replay()
        else:
            self.enter_replay()

    def enter_replay(self):
        self.text.focus_set()
        if self.replay_mode:
            return
        self.menu_request += 1
        view = self.views[self.active]
        view.sort, view.show_all, view.detail, view.raw = self.sort, self.show_all, self.detail, self.all_sensors
        view.query, view.selected = self.search_var.get(), self.selected_key
        if self.snapshot:
            view.scroll = (self.text.yview()[0], self.text.xview()[0])
        self.replay_mode = True
        self.line_map = {}
        self.selected_key = None
        self.replay_selected_key = None
        self.replay_anchor = None
        self.replay_status_note = "Viewing saved clip (read-only)" if self.replay_only else ""
        if self.replay_zoom not in ("all", "high_res"):
            self.replay_zoom = "all"
        self.search_var.set(self.replay_query)
        self._refresh_replay_timeline(jump_to_newest=True)
        if self.replay_bar is not None:
            self.replay_bar.grid()
        self.status.config(text="Replay (read-only): double-click for archived details")
        self.update_tabs()
        self.redraw()
        self.text.yview_moveto(0.0)
        self.text.xview_moveto(0.0)
        self._update_indicator(force=True)

    def exit_replay(self):
        if self.replay_only:
            self.replay_status_note = "Viewing saved clip (read-only)"
            self.status.config(text=self.replay_status_note)
            self.redraw()
            return
        if not self.replay_mode:
            return
        self.menu_request += 1
        self.replay_query = self.search_var.get()
        self.replay_mode = False
        self.replay_line_map = {}
        self.replay_rows_by_key = {}
        self.replay_selected_key = None
        if self.replay_bar is not None:
            self.replay_bar.grid_remove()
        view = self.views[self.active]
        self.sort, self.show_all, self.detail, self.all_sensors = view.sort, view.show_all, view.detail, view.raw
        self.restore_scroll, self.selected_key = view.scroll, view.selected
        self.search_var.set(view.query)
        self.status.config(text="Right-click a process for actions")
        self.update_tabs()
        self.present(self.worker.latest())
        self._update_indicator(force=True)

    def seek_replay(self, index, *, keep_note=False):
        tl = self.replay_timeline or []
        if not tl:
            return
        clamped = max(0, min(len(tl) - 1, int(index)))
        self.replay_cursor = clamped
        if not keep_note:
            self.replay_status_note = ""
        self.menu_request += 1
        self._load_replay_cursor()
        self.redraw()

    def step_replay(self, delta):
        tl = self.replay_timeline or []
        if not tl:
            return
        base = self.replay_cursor if self.replay_cursor >= 0 else len(tl) - 1
        self.seek_replay(base + delta)

    def jump_spike(self, direction):
        recorder = self._recorder()
        if recorder is not None:
            self._refresh_replay_timeline(jump_to_newest=False)
            spikes = recorder.find_spikes(zoom=self.replay_zoom)
        else:
            spikes = [idx for idx, item in enumerate(self.replay_timeline or ())
                      if (item.get("spike_score") or 0.0) >= 1.0]
        tl = self.replay_timeline or []
        spikes = [idx for idx in spikes if 0 <= idx < len(tl)]
        if not spikes:
            self.replay_status_note = "No spikes recorded yet"
            self.status.config(text=self.replay_status_note)
            self.redraw()
            return
        if direction < 0:
            earlier = [idx for idx in spikes if idx < self.replay_cursor]
            target = earlier[-1] if earlier else spikes[-1]
        else:
            later = [idx for idx in spikes if idx > self.replay_cursor]
            target = later[0] if later else spikes[0]
        pos = spikes.index(target) + 1
        self.replay_status_note = f"Spike {pos}/{len(spikes)}"
        self.status.config(text=self.replay_status_note)
        self.seek_replay(target, keep_note=True)

    def toggle_replay_anchor(self):
        tl = self.replay_timeline or []
        if not tl or self.replay_cursor < 0 or self.replay_cursor >= len(tl):
            return
        if self.replay_anchor == self.replay_cursor:
            self.replay_anchor = None
            self.replay_status_note = "Anchor cleared"
        else:
            self.replay_anchor = self.replay_cursor
            self.replay_status_note = "Anchor pinned"
        self.status.config(text=self.replay_status_note)
        self._load_replay_cursor()
        self.redraw()

    def clear_replay_anchor(self):
        self.replay_anchor = None
        self.replay_status_note = "Anchor cleared"
        self.status.config(text=self.replay_status_note)
        self._load_replay_cursor()
        self.redraw()

    def toggle_replay_zoom(self):
        self.replay_zoom = "high_res" if self.replay_zoom == "all" else "all"
        self.replay_status_note = f"Zoom: {'30m 1s' if self.replay_zoom == 'high_res' else 'ALL 6h'}"
        self.status.config(text=self.replay_status_note)
        self._refresh_replay_timeline(jump_to_newest=False)
        self.redraw()

    def export_replay_clip(self):
        recorder = self._recorder()
        if recorder is None:
            self.replay_status_note = "No flight recorder available"
            self.status.config(text=self.replay_status_note)
            self.redraw()
            return
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        dest = filedialog.asksaveasfilename(
            title="Export Flight Recorder clip",
            defaultextension=".sqlite",
            initialfile=f"gpuwatch-clip-{stamp}.sqlite",
            filetypes=[("SQLite clip", "*.sqlite *.db"), ("All files", "*.*")],
            parent=self.root,
        )
        if not dest:
            return
        self.replay_status_note = "Exporting clip..."
        self.status.config(text="Exporting Flight Recorder clip...")
        self.redraw()

        def on_success(info):
            frames = int(info.get("frames", 0))
            rollups = int(info.get("rollups", 0))
            total_frames = frames + rollups
            size_mib = info.get("bytes", 0) / (1024 * 1024)
            out_path = info.get("path", dest)
            msg = f"Exported clip ({total_frames} frames, {size_mib:.2f} MiB) -> {out_path}"
            self.replay_status_note = msg
            self.status.config(text=msg)
            if self.replay_mode:
                self.redraw()

        def on_error(error):
            msg = f"Export failed: {error}"
            self.replay_status_note = msg
            self.status.config(text=msg)
            messagebox.showerror("Could not export clip", error, parent=self.root)
            if self.replay_mode:
                self.redraw()

        self.submit("Could not export clip", lambda: recorder.export_clip(dest), on_success, on_error)

    def select_tab(self, tab, *, automatic=False):
        if not automatic:
            self.text.focus_set()
        if self.replay_only:
            if not automatic:
                self.replay_status_note = "Viewing saved clip (read-only)"
                self.status.config(text=self.replay_status_note)
                self.redraw()
            return
        if self.replay_mode:
            if automatic:
                self.active = tab
                view = self.views[tab]
                self.sort, self.show_all, self.detail, self.all_sensors = view.sort, view.show_all, view.detail, view.raw
                self.worker.set_raw(view.raw)
                self.update_tabs()
                return
            self.exit_replay()
            if tab == self.active:
                return
        if tab == self.active:
            return
        self.menu_request += 1
        view = self.views[self.active]
        view.sort, view.show_all, view.detail, view.raw = self.sort, self.show_all, self.detail, self.all_sensors
        view.query, view.selected = self.search_var.get(), self.selected_key
        if self.snapshot:
            view.scroll = (self.text.yview()[0], self.text.xview()[0])
        self.active = tab
        view = self.views[tab]
        self.sort, self.show_all, self.detail, self.all_sensors = view.sort, view.show_all, view.detail, view.raw
        self.restore_scroll, self.selected_key = view.scroll, view.selected
        self.search_var.set(view.query)
        self.worker.set_raw(view.raw)
        self.worker.select_tab(tab)
        self.update_tabs()
        self.present(self.worker.latest())

    def switch_key(self, event):
        if self.replay_only:
            self.replay_status_note = "Viewing saved clip (read-only)"
            self.status.config(text=self.replay_status_note)
            self.redraw()
            return "break"
        self.select_tab("gpu" if self.active == "cpu" else "cpu")
        return "break"

    def _replay_nav_event(self, key):
        if not self.replay_mode:
            return None
        self.handle_key(key)
        return "break"

    def search_changed(self, *_):
        self.menu_request += 1
        if self.search_job is not None:
            self.root.after_cancel(self.search_job)
        self.search_job = self.root.after(100, self.apply_search)

    def apply_search(self):
        self.search_job = None
        self.redraw()

    def finish_search(self, event):
        self.text.focus_set()
        return "break"

    def clear_search(self, event):
        self.search_var.set("")
        return self.finish_search(event)

    def present(self, packet):
        self.snapshot = packet
        self.line_map = {}
        self.rows_by_key = {}
        if packet:
            self.rows_by_key = {process_key(row): row for row in packet["rows"]}
            if self.selected_key not in self.rows_by_key:
                self.selected_key = None
            self.redraw()
            return
        error = self.worker.errors.get(self.active)
        if error and self.active == "gpu":
            self.write_message(f" [1] GPUWatch\n\n NVIDIA monitoring unavailable\n\n {error}\n\n"
                               " Press r to retry  /  Press 2 for CPUWatch", "#ffbe6b")
        elif error:
            self.write_message(f"{error}\n\nPress r to retry.", "#ff7777")
        else:
            self.write_message("Paused. Press p to resume." if self.paused else "Starting sensors...", FG)

    def poll(self):
        if self.closing:
            return
        try:
            self.poll_frame()
        except tk.TclError as exc:
            if not self.closing:
                self.status.configure(text=f"Window update failed: {exc}")
        finally:
            if not self.closing:
                self.root.after(70, self.poll)

    def poll_frame(self):
        self.actions.poll()
        if self.closing:
            return
        packet = self.worker.poll()
        if not self.replay_only and self.active != self.worker.active:
            self.select_tab(self.worker.active, automatic=True)
        if self.last_error != self.worker.errors:
            self.last_error = dict(self.worker.errors)
            self.update_tabs()
        if packet is not None:
            if self.replay_mode:
                if not packet.get("fatal"):
                    self.snapshot = packet
                    self.frames += 1
                    self._refresh_replay_timeline(jump_to_newest=False)
                    self.redraw()
                    if getattr(self.args, "ticks", 0) and self.frames >= self.args.ticks:
                        self.root.after_idle(self.close)
            else:
                if packet.get("fatal"):
                    self.present(None)
                else:
                    self.present(packet)
                    self.frames += 1
                    if getattr(self.args, "ticks", 0) and self.frames >= self.args.ticks:
                        self.root.after_idle(self.close)
        self._update_indicator(force=(packet is not None))

    def write_message(self, message, color):
        with hold_redraw(self.text):
            self.text.configure(state="normal")
            self.text.tag_configure("message", foreground=color)
            self.text.replace("1.0", "end-1c", message, ("message",))
            self.text.configure(state="disabled")
        self.frame_lines = None

    def style_tag(self, style):
        if style is None:
            return ()
        # Discard row metadata when caching colors/fonts, so changing PIDs cannot
        # grow the Tk style table over the lifetime of the monitor.
        foreground = style.color.get_truecolor().hex if style.color and not style.color.is_default else FG
        background = style.bgcolor.get_truecolor().hex if style.bgcolor and not style.bgcolor.is_default else BG
        if style.dim:
            foreground = MUTED
        if style.reverse:
            foreground, background = background, foreground
        key = foreground, background, bool(style.bold), bool(style.underline)
        if key not in self.styles:
            tag = f"rich_{len(self.styles)}"
            self.text.tag_configure(tag, foreground=foreground, background=background,
                                    font=self.bold_font if style.bold else self.normal_font,
                                    underline=bool(style.underline))
            self.styles[key] = tag
        return (self.styles[key],)

    def _replay_view_state(self):
        stats = self._history_stats()
        live_ts = None
        if not self.replay_only:
            if self.snapshot and self.snapshot.get("timestamp") is not None:
                live_ts = self.snapshot["timestamp"]
            elif stats.get("newest_ts") is not None:
                live_ts = stats["newest_ts"]
        elif stats.get("newest_ts") is not None:
            live_ts = stats["newest_ts"]
        return gpuwatch_replay_render.ReplayViewState(
            frame=self.replay_frame,
            diff=self.replay_diff,
            timeline=list(self.replay_timeline or ()),
            cursor=self.replay_cursor,
            anchor=self.replay_anchor,
            stats=stats,
            zoom=self.replay_zoom,
            sort=self.replay_sort,
            query=self.search_var.get(),
            detail=self.replay_detail,
            live_ts=live_ts,
            recording_active=(not self.replay_only) and (not self.paused),
            status_note=self.replay_status_note,
        )

    def _lines_to_frame(self, lines):
        frame = []
        for segments in lines:
            runs = []
            for segment in segments:
                if segment.control or not segment.text:
                    continue
                tags = self.style_tag(segment.style)
                if runs and runs[-1][1] == tags:
                    runs[-1] = (runs[-1][0] + segment.text, tags)
                else:
                    runs.append((segment.text, tags))
            runs.append(("\n", ()))
            frame.append(tuple(runs))
        return tuple(frame)

    def redraw(self):
        if self.closing:
            return
        if self.replay_mode:
            width = getattr(self.args, "width", 0) or max(
                260 if self.replay_detail else 190,
                (self.text.winfo_width() - 10) // max(1, self.normal_font.measure("0")),
            )
            state = self._replay_view_state()
            replay_rows, self.replay_rows_by_key = _build_replay_rows_map(
                self.replay_frame, self.replay_diff, self.replay_before_frame
            )
            self.line_map = {}
            lines, self.replay_line_map = render_replay_wall(self.backend, state, width, replay_rows)
            if self.replay_selected_key not in self.replay_rows_by_key:
                self.replay_selected_key = None
            self.apply_frame(self._lines_to_frame(lines))
            return
        if self.snapshot is None:
            return
        width = self.args.width or max(260 if self.detail else 190,
                                       (self.text.winfo_width() - 10) // max(1, self.normal_font.measure("0")))
        lines, self.line_map = render_wall(self.backend, self.snapshot, width, self.sort,
                                           self.show_all, self.detail, self.all_sensors, self.interval, self.paused,
                                           self.search_var.get())
        self.apply_frame(self._lines_to_frame(lines))
        if self.restore_scroll is not None:
            y, x = self.restore_scroll
            self.text.yview_moveto(y)
            self.text.xview_moveto(x)
            self.restore_scroll = None

    def apply_frame(self, frame):
        if frame == self.frame_lines:
            self.highlight_selection()
            return
        if self.frame_lines is None:
            edits = [("replace", 0, 0, 0, len(frame))]
        else:
            edits = [edit for edit in SequenceMatcher(None, self.frame_lines, frame, autojunk=False).get_opcodes()
                     if edit[0] != "equal"]
        y, x = self.text.yview()[0], self.text.xview()[0]
        with hold_redraw(self.text):
            self.text.configure(state="normal")
            # Work backwards so inserting/removing rows cannot shift later indexes.
            # A single Tcl replace call writes every colored run in each region.
            for _, start, stop, new_start, new_stop in reversed(edits):
                args = [item for line in frame[new_start:new_stop] for run in line for item in run]
                if not args:
                    args = ["", ()]
                end = "end-1c" if self.frame_lines is None else f"{stop + 1}.0"
                self.text.replace(f"{start + 1}.0", end, *args)
            self.frame_lines = frame
            self.highlight_selection()
            self.text.configure(state="disabled")
            self.text.yview_moveto(y)
            self.text.xview_moveto(x)

    def resized(self, _):
        if self.resize_job is not None:
            self.root.after_cancel(self.resize_job)
        self.resize_job = self.root.after(120, self.redraw_after_resize)

    def redraw_after_resize(self):
        self.resize_job = None
        self.redraw()

    def key_event(self, event):
        if event.widget is self.search or event.state & 4:  # Keep normal Ctrl+C text copying available.
            return
        keysym = getattr(event, "keysym", "")
        if self.replay_mode and keysym in ("Left", "Right", "Home", "End"):
            if keysym in ("Left", "Right") and (getattr(event, "state", 0) & 1):
                self.handle_key(f"Shift-{keysym}")
            else:
                self.handle_key(keysym)
            return "break"
        self.handle_key(event.char)

    def handle_key(self, key):
        if key == "\x1b" and self.replay_mode and not self.replay_only:
            self.exit_replay()
            return
        if key in ("q", "Q", "\x1b"):
            self.close()
            return
        if key in ("h", "H"):
            self.toggle_replay()
            return
        if key == "/":
            self.search.focus_set()
            self.search.selection_range(0, "end")
            return
        if self.replay_mode:
            if key in ("1", "2", "\t"):
                self.select_tab({"1": "gpu", "2": "cpu"}.get(key, "gpu" if self.active == "cpu" else "cpu"))
            elif key == "Left":
                self.step_replay(-1)
            elif key == "Right":
                self.step_replay(1)
            elif key == "Shift-Left":
                self.step_replay(-10)
            elif key == "Shift-Right":
                self.step_replay(10)
            elif key == "Home":
                self.seek_replay(0)
            elif key == "End":
                self.seek_replay(len(self.replay_timeline or ()) - 1)
            elif key == "[":
                self.jump_spike(-1)
            elif key == "]":
                self.jump_spike(1)
            elif key == "m":
                self.toggle_replay_anchor()
            elif key == "M":
                self.clear_replay_anchor()
            elif key in ("z", "Z"):
                self.toggle_replay_zoom()
            elif key in ("s", "S"):
                sorts = gpuwatch_replay_render.REPLAY_SORTS
                cur = self.replay_sort if self.replay_sort in sorts else sorts[0]
                self.replay_sort = sorts[(sorts.index(cur) + 1) % len(sorts)]
                self.menu_request += 1
                self.redraw()
            elif key in ("c", "C"):
                self.replay_detail = not self.replay_detail
                self.menu_request += 1
                self.redraw()
            elif key in ("e", "E"):
                self.export_replay_clip()
            elif key == "p":
                if self.replay_only:
                    self.replay_status_note = "Viewing saved clip (read-only)"
                    self.status.config(text=self.replay_status_note)
                else:
                    self.paused = not self.paused
                    self.worker.set_paused(self.paused)
                    self._update_indicator(force=True)
                self.redraw()
            return
        if key in ("1", "2", "\t"):
            self.select_tab({"1": "gpu", "2": "cpu"}.get(key, "gpu" if self.active == "cpu" else "cpu"))
            return
        if key in ("s", "a", "d", "c"):
            self.menu_request += 1
        if key == "p":
            self.paused = not self.paused
            self.worker.set_paused(self.paused)
            self._update_indicator(force=True)
        elif key == "s":
            sorts = self.backend.SORTS if self.active == "gpu" else cpuwatch.SORTS
            self.sort = sorts[(sorts.index(self.sort) + 1) % len(sorts)]
        elif key == "a":
            self.show_all = not self.show_all
        elif key == "c":
            self.detail = not self.detail
        elif key == "d":
            self.all_sensors = not self.all_sensors
            self.worker.set_raw(self.all_sensors)
        elif key in ("+", "=", "-"):
            self.interval = max(0.5, min(10.0, self.interval + (0.5 if key != "-" else -0.5)))
            self.worker.set_interval(self.interval)
            self._update_indicator(force=True)
        elif key == "r":
            self.worker.retry()
            self.present(self.worker.latest())
            return
        else:
            return
        if self.snapshot is None:
            self.present(None)
        else:
            self.redraw()

    def highlight_selection(self):
        self.text.tag_remove("process_selection", "1.0", "end")
        if self.replay_mode:
            if self.replay_selected_key is not None and self.replay_line_map:
                for line, key in self.replay_line_map.items():
                    if key == self.replay_selected_key:
                        self.text.tag_add("process_selection", f"{line}.0", f"{line}.end")
        elif self.selected_key is not None:
            for line, key in self.line_map.items():
                if key == self.selected_key:
                    self.text.tag_add("process_selection", f"{line}.0", f"{line}.end")
        self.text.tag_raise("process_selection")

    def select_at(self, event):
        self.text.focus_set()
        self.menu_request += 1
        line = int(self.text.index(f"@{event.x},{event.y}").split(".")[0])
        if self.replay_mode:
            self.replay_selected_key = (self.replay_line_map or {}).get(line)
            self.highlight_selection()
            return
        self.selected_key = self.line_map.get(line)
        self.highlight_selection()

    def selected_row(self):
        if self.replay_mode:
            return None
        if hasattr(self, "line_map") and self.selected_key not in self.line_map.values():
            return None
        return self.rows_by_key.get(self.selected_key)

    def selected_replay_row(self):
        if not self.replay_mode or self.replay_selected_key is None:
            return None
        if self.replay_line_map is not None and self.replay_selected_key not in self.replay_line_map.values():
            return None
        return (self.replay_rows_by_key or {}).get(self.replay_selected_key)

    def submit(self, title, work, success=None, failure=None):
        def complete(value, error):
            if error is not None:
                if failure:
                    failure(error)
                else:
                    messagebox.showerror(title, error, parent=self.root)
            elif success:
                success(value)
            else:
                self.status.config(text=value)

        if self.actions is not None:
            self.actions.submit(work, complete)
        else:
            # The headless controller has no Tk event loop to drain callbacks.
            try:
                value = work()
            except Exception as exc:
                complete(None, str(exc))
            else:
                complete(value, None)

    def context_menu(self, event):
        self.select_at(event)
        if self.replay_mode:
            row = self.selected_replay_row()
            if row is None or self.replay_menu is None:
                return
            has_cmd = bool(row.get("cmdline"))
            self.replay_menu.entryconfigure("Archived details...", state="normal")
            self.replay_menu.entryconfigure("Copy command line", state="normal" if has_cmd else "disabled")
            self.status.config(text=f"Archived PID {row.get('pid')} (read-only)")
            try:
                self.replay_menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.replay_menu.grab_release()
            return
        row = self.selected_row()
        if row is None:
            return
        key = process_key(row)
        request = self.menu_request

        def post(access):
            line = int(self.text.index(f"@{event.x},{event.y}").split(".")[0])
            if (request != self.menu_request or key != self.selected_key
                    or self.line_map.get(line) != key or not self.selected_row()):
                return
            self.eco_enabled = access["eco_state"] == "Enabled"
            for label, allowed in (("End process...", access["end"]), ("End application...", access["end"]),
                                   ("Set priority", access["priority"]), ("Efficiency Mode (EcoQoS)", access["eco"]),
                                   ("Process details...", bool(key[1])), ("Copy command line", bool(key[1])),
                                   ("Open file location", bool(key[1]))):
                self.menu.entryconfigure(label, state="normal" if allowed else "disabled")
            self.status.config(text=access["reason"] or f"PID {key[0]}   EcoQoS {access['eco_state'] or '-'}")
            try:
                self.menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.menu.grab_release()

        self.submit("Could not verify process", lambda: actions.action_availability(*key), post)

    def set_priority(self, priority):
        if self.replay_mode:
            return
        row = self.selected_row()
        if not row:
            return
        key = process_key(row)
        if priority == "High" and not messagebox.askyesno(
                "Set High priority?", f"Give PID {key[0]} High priority? Other programs may become unresponsive.",
                icon="warning", default="no", parent=self.root):
            return
        self.submit("Could not set priority", lambda: actions.set_process_priority(*key, priority))

    def toggle_eco(self):
        if self.replay_mode:
            return
        row = self.selected_row()
        if row:
            key, enabled = process_key(row), not self.eco_enabled
            self.submit("Could not change EcoQoS", lambda: actions.set_process_eco_qos(*key, enabled))

    def open_location(self):
        if self.replay_mode:
            return
        row = self.selected_row()
        if row:
            key = process_key(row)
            self.submit("Could not open file location",
                        lambda: actions.open_file_location(actions.get_process_executable(*key)))

    @staticmethod
    def command_line(row):
        return subprocess.list2cmdline(row["e"].get("cmdline") or [])

    def copy_replay_command(self):
        row = self.selected_replay_row()
        if not row:
            return
        cmdline = row.get("cmdline")
        if isinstance(cmdline, (list, tuple)):
            text = " ".join(str(part) for part in cmdline)
        else:
            text = str(cmdline or "")
        if not text:
            self.status.config(text=f"No archived command line for PID {row.get('pid')}")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.status.config(text=f"Copied archived command line for PID {row.get('pid')}")

    def copy_command(self):
        if self.replay_mode:
            self.copy_replay_command()
            return
        row = self.selected_row()
        if not row:
            return
        key = process_key(row)

        def copy(command):
            self.root.clipboard_clear()
            self.root.clipboard_append(command)
            self.status.config(text=f"Copied command line for PID {key[0]}")

        self.submit("Could not copy command line", lambda: actions.get_process_command_line(*key), copy)

    def show_replay_details(self):
        row = self.selected_replay_row()
        if row is None:
            return
        sections = format_archived_process_details(row, self.replay_frame)
        popup = tk.Toplevel(self.root)
        popup.title(f"gpuwatch | Archived Process Snapshot | {row.get('name') or 'process'} | PID {row.get('pid')}")
        popup.geometry("1050x540")
        popup.configure(bg=BG)
        popup.after_idle(lambda: dark_caption(popup))
        details = tk.Text(popup, bg=BG, fg=FG, font=self.normal_font, wrap="word",
                          highlightthickness=0, borderwidth=0, padx=8, pady=6)
        scroll = tk.Scrollbar(popup, command=details.yview)
        scroll.pack(side="right", fill="y")
        details.configure(yscrollcommand=scroll.set)
        details.pack(fill="both", expand=True)
        details.tag_configure("section", foreground="#ff9ef0", font=self.bold_font, spacing1=10, spacing3=3)
        details.tag_configure("field", foreground="#99aaba", font=self.bold_font)
        for section, fields in sections.items():
            details.insert("end", section + "\n", "section")
            for field, value in fields.items():
                details.insert("end", f"{field:<23} ", "field")
                details.insert("end", str(value) + "\n")
        details.configure(state="disabled")
        popup.bind("<Escape>", lambda _: popup.destroy())

    def show_details(self, event=None):
        if event is not None:
            self.select_at(event)
        if self.replay_mode:
            self.show_replay_details()
            return
        row = self.selected_row()
        if row is None:
            return
        popup = tk.Toplevel(self.root)
        popup.title(f"gpuwatch | {row['e'].get('name') or 'process'} | PID {row['pid']}")
        popup.geometry("1050x520")
        popup.configure(bg=BG)
        popup.after_idle(lambda: dark_caption(popup))
        details = tk.Text(popup, bg=BG, fg=FG, font=self.normal_font, wrap="word",
                          highlightthickness=0, borderwidth=0, padx=8, pady=6)
        scroll = tk.Scrollbar(popup, command=details.yview)
        scroll.pack(side="right", fill="y")
        details.configure(yscrollcommand=scroll.set)
        details.pack(fill="both", expand=True)
        details.tag_configure("section", foreground="#68dfff", font=self.bold_font, spacing1=10, spacing3=3)
        details.tag_configure("field", foreground="#99aaba", font=self.bold_font)
        details.insert("end", "Loading process details...")
        details.configure(state="disabled")
        popup.bind("<Escape>", lambda _: popup.destroy())
        key = process_key(row)

        def display(sections):
            if not popup.winfo_exists():
                return
            details.configure(state="normal")
            details.delete("1.0", "end")
            for section, fields in sections.items():
                details.insert("end", section + "\n", "section")
                for field, value in fields.items():
                    details.insert("end", f"{field:<23} ", "field")
                    details.insert("end", str(value) + "\n")
            details.configure(state="disabled")

        self.submit("Could not inspect process", lambda: actions.inspect_process_details(*key, row), display,
                    lambda error: display({"Process unavailable": {"Reason": error}}))

    def end_selected(self):
        if self.replay_mode:
            return
        row = self.selected_row()
        if row is None:
            return
        # A modal dialog runs a nested event loop; retain the observed identity
        # even if the sample or highlighted row changes while it is open.
        pid, created = process_key(row)
        name = row["e"].get("name") or "this process"
        if not messagebox.askyesno("End process?", f"End {name} (PID {pid})?\n\nUnsaved work in that process may be lost.",
                                  parent=self.root, icon="warning", default="no"):
            return
        self.submit("Could not end process", lambda: end_process(pid, created))

    def end_selected_application(self):
        if self.replay_mode:
            return
        row = self.selected_row()
        if row is None:
            return
        key = process_key(row)
        self.submit("Could not end application", lambda: capture_application(*key), self.confirm_application)

    def confirm_application(self, plan):
        prompt = (f"End {plan.root.name} (main PID {plan.root.pid}) and its children?\n\n"
                  f"{len(plan.targets)} process(es) will be ended. Unsaved work may be lost.")
        if not messagebox.askyesno("End application?", prompt, parent=self.root,
                                  icon="warning", default="no"):
            return
        self.submit("Could not end application", lambda: end_application(plan))

    def close(self):
        if self.closing:
            return
        self.closing = True
        self.actions.close()
        self.worker.close(wait=False)
        self.root.destroy()


def run_gui(args, backend):
    # Tk supports Unicode even when the windowed EXE has no stdout encoding.
    import gpuwatch_shared
    backend.FULL, backend.EMPTY = gpuwatch_shared.FULL, gpuwatch_shared.EMPTY = "\u2588", "\u2591"
    try:
        backend.ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass
    root = tk.Tk()
    try:
        wall = DataWall(root, backend, args)
    except Exception:
        root.destroy()
        raise
    try:
        root.mainloop()
    finally:
        wall.actions.close()
        wall.actions.thread.join(timeout=3)
        wall.worker.close()
    return 0
