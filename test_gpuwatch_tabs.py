"""Headless tab, process safety and VRAM accounting regressions."""

import io
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch, MagicMock

from rich.segment import Segment
from rich.style import Style

import gpuwatch
import gpuwatch_gui as gui
import gpuwatch_runtime as runtime
import test_gpuwatch as original
import test_gpuwatch_gui as original_gui
from test_cpuwatch import row, snapshot


class BrokenCounterTests(unittest.TestCase):
    def scenario(self, resident, dedicated, adapter=0):
        counter = original.process_counter
        state = original.AttributionTests().make_state(counters={
            "pmem_local": [(counter(10), resident), (counter(20), 123)],
            "pmem_ded": [(counter(10), dedicated), (counter(20), 987)],
            "pmem_sh": [(counter(10), 100), (counter(20), 33)],
            "amem_ded": [(original.NVIDIA_LUID + "_phys_0", adapter)]})
        state.tick()
        self.assertEqual(state.sh_sum, 133)
        return state, next(r for r in state.rows if r["pid"] == 10)

    def test_exact_resident_and_dedicated_threshold_is_valid(self):
        threshold = 2 * 1024 ** 3 * 1.05 + 64 * gpuwatch.MiB
        state, item = self.scenario(threshold, threshold)
        self.assertFalse(item["bogus"] or item["ded_bad"])
        self.assertEqual(state.ded_sum, threshold + 123)
        self.assertEqual((state.bogus, state.bogus_ded), (0, 0))

    def test_invalid_dedicated_does_not_exclude_resident(self):
        threshold = 2 * 1024 ** 3 * 1.05 + 64 * gpuwatch.MiB
        state, item = self.scenario(333, threshold + 1)
        self.assertFalse(item["bogus"])
        self.assertTrue(item["ded_bad"])
        self.assertEqual((state.bogus, state.bogus_ded, state.ded_sum), (0, 1, 456))

    def test_bogus_excluded_once_even_if_dedicated_invalid(self):
        threshold = 2 * 1024 ** 3 * 1.05 + 64 * gpuwatch.MiB
        state, item = self.scenario(threshold + 1, threshold + 1)
        self.assertTrue(item["bogus"] and item["ded_bad"])
        self.assertEqual((state.bogus, state.bogus_ded, state.ded_sum), (1, 0, 123))
        self.assertIs(state.rows[-1], item)
        output = io.StringIO()
        gpuwatch.Console(file=output, width=260).print(gpuwatch.render_procs(state, 260, 10))
        self.assertIn("bad*", output.getvalue())

    def test_higher_adapter_threshold_takes_precedence(self):
        adapter = 5 * 1024 ** 3
        limit = adapter * 1.05 + 64 * gpuwatch.MiB
        state, item = self.scenario(limit, 0, adapter)
        self.assertEqual(state.ded_sum, limit + 123)
        self.assertFalse(item["bogus"])
        state, item = self.scenario(limit + 1, 0, adapter)
        self.assertTrue(item["bogus"])
        self.assertEqual(state.ded_sum, 123)


class GuiTests(unittest.TestCase):
    def setUp(self):
        wall = self.wall = gui.DataWall.__new__(gui.DataWall)
        wall.root, wall.text, wall.status, wall.worker = Mock(), Mock(), Mock(), Mock()
        wall.backend = gpuwatch
        wall.views = {"gpu": runtime.View("vram"), "cpu": runtime.View("cpu")}
        wall.active, wall.sort = "gpu", "gpu"
        wall.worker.errors = {}
        wall.worker.latest.return_value = None
        wall.tab_buttons = {"gpu": Mock(), "cpu": Mock()}
        wall.paused, wall.interval, wall.closing = False, 1.5, False
        wall.detail, wall.show_all, wall.all_sensors = True, False, True
        wall.search, wall.search_var, wall.search_job = Mock(), Mock(), None
        self.query = "test"
        wall.search_var.get.side_effect = lambda: self.query
        wall.search_var.set.side_effect = lambda value: setattr(self, "query", value)
        wall.menu_request = 0
        wall.text.xview.return_value = (0.25, 1)
        wall.text.yview.return_value = (0.45, 1)
        wall.text.index.return_value = "1.0"
        wall.snapshot = snapshot([row(102)])
        wall.write_message = Mock()
        wall.selected_key = (102, 1.0)
        wall.rows_by_key = {wall.selected_key: wall.snapshot["rows"][0]}
        wall.line_map = {1: wall.selected_key}
        wall.menu = Mock()
        wall.highlight_selection = Mock()
        wall.restore_scroll = None
        wall.args = SimpleNamespace(width=190)

    def test_tab_switch_remembers_view_on_each_side(self):
        w = self.wall
        w.handle_key("2")
        self.assertEqual(w.sort, "cpu")
        self.assertFalse(w.detail or w.all_sensors)
        self.assertTrue(w.show_all)
        self.assertEqual(self.query, "")
        self.query = "compile"
        w.handle_key("s")
        self.assertEqual(w.sort, "ram")
        self.assertEqual(w.switch_key(None), "break")
        self.assertEqual((w.active, w.sort, self.query, w.restore_scroll), ("gpu", "gpu", "test", (.45, .25)))
        self.assertTrue(w.detail and w.all_sensors)
        self.assertEqual(w.selected_key, (102, 1.0))
        w.handle_key("\t")
        self.assertEqual((self.query, w.sort), ("compile", "ram"))

    def test_search_focus_typing_and_clipboard_do_not_trigger_hotkeys(self):
        w = self.wall
        with patch.object(w, "handle_key") as handle:
            for ch in "pqscd/12":
                w.key_event(SimpleNamespace(widget=w.search, char=ch, state=0))
            for ch in "cv":
                w.key_event(SimpleNamespace(widget=w.text, char=ch, state=4))
            handle.assert_not_called()
        w.handle_key("/")
        w.search.focus_set.assert_called_once()
        self.assertEqual(w.finish_search(None), "break")
        self.assertEqual(self.query, "test")
        self.assertEqual(w.clear_search(None), "break")
        self.assertEqual(self.query, "")

    def test_search_debounce_and_automatic_fallback_focus(self):
        w = self.wall
        w.root.after.return_value = "job-1"
        w.search_changed()
        w.search_changed()
        w.root.after_cancel.assert_called_once_with("job-1")
        w.worker.errors = {"gpu": "No NVIDIA device"}
        w.select_tab("cpu", automatic=True)
        w.text.focus_set.assert_not_called()
        w.handle_key("1")
        self.assertIn("NVIDIA monitoring unavailable", w.write_message.call_args.args[0])
        self.assertIn("unavailable", w.tab_buttons["gpu"].configure.call_args.kwargs["text"])

    def test_cpu_and_gpu_filters_use_metadata_only(self):
        cpu_packet = snapshot([row(201), row(302)])
        _, mapping = gui.render_wall(gpuwatch, cpu_packet, 190, "cpu", True, False, False, 1.0, True, "302")
        self.assertEqual(set(mapping.values()), {(302, 1.0)})
        gpu_packet = original_gui.snapshot([original_gui.process_row(201, 7, arguments=["--beta"])])
        self.assertEqual(len(gui.make_state(gpu_packet, "pid", True, False, 1, True, "BETA").rows), 1)
        self.assertEqual(gui.make_state(gpu_packet, "pid", True, False, 1, True, "none").rows, [])

    def test_redraw_updates_identity_even_on_identical_visible_text(self):
        w = self.wall
        w.style_tag = Mock(return_value=())
        w.frame_lines = ((("A", ()), ("\n", ())),)
        with patch.object(gui, "render_wall", return_value=([[Segment("A", Style())]], {1: (102, 2.0)})):
            w.redraw()
        self.assertEqual(w.line_map, {1: (102, 2.0)})
        w.text.replace.assert_not_called()
        self.assertIsNone(w.selected_row())

    def test_menu_controls_by_label_and_disables_unsupported_actions(self):
        w = self.wall
        access = dict(eco=False, priority=True, end=False, reason="Unavailable", eco_state=None)
        with patch.object(gui.actions, "action_availability", return_value=access):
            w.context_menu(Mock())
        configured = {call.args[0]: call.kwargs["state"] for call in w.menu.entryconfigure.call_args_list}
        self.assertTrue(all(isinstance(k, str) for k in configured))
        self.assertEqual(configured["Set priority"], "normal")
        self.assertEqual(configured["End process..."], "disabled")
        self.assertEqual(configured["Efficiency Mode (EcoQoS)"], "disabled")
        w.menu.tk_popup.assert_called_once()

    def test_moved_or_hidden_row_cancels_pending_menu(self):
        w = self.wall
        w.actions = Mock()
        w.context_menu(Mock())
        callback = w.actions.submit.call_args.args[1]
        w.line_map = {1: (345, 5.0)}
        callback({}, None)
        w.menu.tk_popup.assert_not_called()
        self.assertIsNone(w.selected_row())

    def test_high_priority_requires_default_no_and_uses_captured_key(self):
        w = self.wall
        with patch.object(gui.messagebox, "askyesno", return_value=False) as confirm, \
                patch.object(gui.actions, "set_process_priority") as set_priority:
            w.set_priority("High")
            self.assertEqual(confirm.call_args.kwargs["default"], "no")
            set_priority.assert_not_called()
            def refresh(*args, **kwargs):
                w.selected_key = (555, 1234)
                return True
            confirm.side_effect = refresh
            w.set_priority("High")
            set_priority.assert_called_once_with(102, 1.0, "High")

    def test_process_action_runs_off_tk_and_callback_runs_on_caller(self):
        w = self.wall
        w.actions = gui.ActionQueue()
        started, resume = threading.Event(), threading.Event()
        worker_ids, callback_ids = [], []
        w.status.config.side_effect = lambda **kw: callback_ids.append(threading.get_ident())
        def end(pid, created):
            worker_ids.append(threading.get_ident())
            started.set()
            resume.wait(2)
            return "Finished"
        try:
            with patch.object(gui, "end_process", side_effect=end), patch.object(gui.messagebox, "askyesno", return_value=True):
                w.end_selected()
                self.assertTrue(started.wait(1))
                w.status.config.assert_not_called()
                resume.set()
                callback, result, error = w.actions.results.get(timeout=2)
                callback(result, error)
                self.assertNotEqual(worker_ids, [threading.get_ident()])
                self.assertEqual(callback_ids, [threading.get_ident()])
        finally:
            resume.set()
            w.actions.close()
            w.actions.thread.join(timeout=1)

    def test_pause_and_interval_are_global(self):
        w = self.wall
        w.redraw = Mock()
        w.handle_key("p")
        w.select_tab("cpu")
        w.handle_key("+")
        w.worker.set_paused.assert_called_once_with(True)
        w.worker.set_interval.assert_called_once_with(2.0)
        self.assertTrue(w.paused)


class ShellTests(unittest.TestCase):
    def test_initialization_and_poll_entirely_headless(self):
        root = MagicMock()
        root.winfo_screenwidth.return_value = 1600
        root.winfo_screenheight.return_value = 900
        args = SimpleNamespace(tab="cpu", gpu=0, interval=1, detail=False, width=190, ticks=0)
        with patch.object(gui, "tk") as tk, patch.object(gui, "ttk"), patch.object(gui, "font"), \
                patch.object(gui, "ActionQueue"), patch.object(gui, "OverflowScrollbar"), \
                patch.object(gui, "hold_redraw"), patch.object(gui, "DashboardCoordinator") as co:
            tk.StringVar.return_value.get.return_value = ""
            worker = co.return_value
            worker.active = "cpu"
            worker.errors = {}
            worker.poll.return_value = snapshot([row(889)])
            wall = gui.DataWall(root, gpuwatch, args)
            wall.poll()
            self.assertEqual(wall.frames, 1)
            self.assertEqual(set(wall.line_map.values()), {(889, 1.0)})
            self.assertEqual(set(wall.tab_buttons), {"cpu", "gpu"})
            self.assertIn("<Shift-Tab>", {c.args[0] for c in wall.text.bind.call_args_list})
            self.assertIn("<Escape>", {c.args[0] for c in wall.search.bind.call_args_list})
            wall.close()
            worker.close.assert_called_once_with(wait=False)
            root.destroy.assert_called_once()
            tk.Tk.assert_not_called()

    def test_queue_drops_new_jobs_after_shutdown(self):
        queue = gui.ActionQueue()
        queue.close()
        job = Mock()
        queue.submit(job, Mock())
        queue.thread.join(timeout=1)
        job.assert_not_called()
        self.assertFalse(queue.thread.is_alive())

    def test_verification_build_returns_before_replacement(self):
        script = (Path(__file__).parent / "build.cmd").read_text(encoding="utf8").lower()
        verify = script.index("--verify-only")
        self.assertLess(script.index("python -m pyinstaller"), verify)
        stop = script.index("exit /b 0", verify)
        self.assertLess(stop, script.index("copy /y"))
