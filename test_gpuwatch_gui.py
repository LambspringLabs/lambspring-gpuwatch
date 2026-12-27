"""Headless regressions for text-wall selection and confirmed process actions.

The renderer uses fake snapshots. Tk widgets and process actions are mocked.
Run with: python -m unittest -v test_gpuwatch_gui
"""
import importlib.util
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

import pynvml
from rich.segment import Segment
from rich.style import Style
from rich.text import Text

import gpuwatch_gui as gui
import gpuwatch_runtime as runtime


# Reuse the real Rich process renderer without opening native counter sessions.
_spec = importlib.util.spec_from_file_location("gui_backend_under_test", Path(__file__).with_name("gpuwatch.py"))
backend = importlib.util.module_from_spec(_spec)
with mock.patch("ctypes.WinDLL", create=True), mock.patch.object(pynvml, "nvmlInit") as _init:
    _spec.loader.exec_module(backend)
    assert not _init.called


def process_row(pid, created, name="ordinary.exe", active=True, arguments=None):
    memory = 64 * backend.MiB if active else 0
    return {
        "pid": pid,
        "e": {"pid": pid, "created": created, "name": name,
              "cmdline": [name] + (arguments or []), "exe": name,
              "cpu": 0, "rss": 2 * backend.MiB, "stack": []},
        "local": memory, "ded": memory, "sh": 0, "commit": memory,
        "nonlocal": 0, "gpu": 0, "eng": {}, "pu": None,
        "cuda": False, "gfx": False, "bogus": False, "ded_bad": False,
    }


def snapshot(rows):
    return {"static": {"name": "Test GPU"}, "sample": {}, "rows": rows,
            "ai": {"ollama": [], "lms": [], "ollama_version": None,
                   "ollama_err": None, "lms_err": None},
            "pdh_errors": {}, "system": {}, "nv_luid": "test-luid"}


class ProcessLineMappingTests(unittest.TestCase):
    def render(self, rows, *, detail=False, show_all=True, sort="pid", width=190):
        # PID-looking text in the other panels must never become actionable.
        with mock.patch.object(backend, "render_header", return_value=Text("4101 sensor reading")), \
                mock.patch.object(backend, "render_sensors", return_value=Text("4102 temperature")), \
                mock.patch.object(backend, "render_memory", return_value=Text("4103 memory bytes")), \
                mock.patch.object(backend, "render_ai", return_value=Text("4101 loaded model")), \
                mock.patch.object(backend, "render_footer", return_value=Text("4102 footer")):
            return gui.render_wall(backend, snapshot(rows), width, sort, show_all,
                                   detail, False, 1.0, False)

    def test_visible_pid_text_without_row_metadata_is_not_an_action_target(self):
        row = process_row(4101, 100.0)
        lines = [[Segment("4101 ordinary.exe")],
                 [Segment("4101 temperature", Style(color="cyan"))]]
        self.assertEqual(gui.map_process_lines(lines, [row]), {})

    def test_stale_metadata_for_a_reused_pid_is_not_an_action_target(self):
        row = process_row(4101, 200.0)
        lines = [[Segment("old row", Style(meta={"gpuwatch_process": (4101, 100.0)}))],
                 [Segment("new row", Style(meta={"gpuwatch_process": (4101, 200.0)}))]]
        self.assertEqual(gui.map_process_lines(lines, [row]), {2: (4101, 200.0)})

    def test_real_process_rows_map_only_their_own_lines(self):
        rows = [process_row(4101, 100.0), process_row(4102, 200.0)]
        lines, mapping = self.render(rows)
        self.assertEqual(set(mapping.values()), {(4101, 100.0), (4102, 200.0)})
        for number, segments in enumerate(lines, 1):
            text = "".join(segment.text for segment in segments)
            if any(label in text for label in ("sensor reading", "temperature", "memory bytes", "loaded model", "footer")):
                self.assertNotIn(number, mapping)

    def test_wrapped_description_lines_keep_the_original_process_identity(self):
        row = process_row(4101, 100.0, arguments=["wrapped description " * 30])
        lines, mapping = self.render([row], detail=True)
        numbers = [number for number, key in mapping.items() if key == (4101, 100.0)]
        self.assertGreater(len(numbers), 1, "Long process detail should wrap to multiple selectable lines")
        continuation = ["".join(segment.text for segment in lines[number - 1])
                        for number in numbers if "4101" not in "".join(segment.text for segment in lines[number - 1])]
        self.assertTrue(continuation, "Selection must work on wrapped lines that do not repeat the PID")

    def test_hidden_idle_process_has_no_selectable_line(self):
        active = process_row(4101, 100.0)
        idle = process_row(4102, 200.0, active=False)
        _, mapping = self.render([active, idle], show_all=False)
        self.assertEqual(set(mapping.values()), {(4101, 100.0)})
        _, mapping = self.render([active, idle], show_all=True)
        self.assertEqual(set(mapping.values()), {(4101, 100.0), (4102, 200.0)})

    def test_sorting_and_narrow_layout_preserve_identity(self):
        rows = [process_row(4101, 100.0, "zeta.exe"), process_row(4102, 200.0, "alpha.exe")]
        _, mapping = self.render(rows, sort="name", width=150)
        self.assertEqual(mapping[min(mapping)], (4102, 200.0))
        self.assertEqual(set(mapping.values()), {(4101, 100.0), (4102, 200.0)})


class ConfirmedProcessActionTests(unittest.TestCase):
    def setUp(self):
        self.row = process_row(4101, 100.0, "original.exe")
        self.wall = gui.DataWall.__new__(gui.DataWall)
        self.wall.root = mock.Mock()
        self.wall.status = mock.Mock()
        self.wall.selected_key = gui.process_key(self.row)
        self.wall.rows_by_key = {self.wall.selected_key: self.row}
        self.confirm = self.enterContext(mock.patch.object(gui.messagebox, "askyesno", return_value=True))
        self.show_error = self.enterContext(mock.patch.object(gui.messagebox, "showerror"))
        self.end = self.enterContext(mock.patch.object(gui, "end_process", return_value="Ended original.exe"))

    def test_confirmation_uses_captured_identity_when_refresh_changes_selection(self):
        def refresh_while_dialog_is_open(*args, **kwargs):
            replacement = process_row(4102, 200.0, "replacement.exe")
            # A refresh can both replace the selected row and invalidate its old data.
            self.row["pid"] = 9999
            self.row["e"]["created"] = 999.0
            self.wall.selected_key = gui.process_key(replacement)
            self.wall.rows_by_key = {self.wall.selected_key: replacement}
            return True

        self.confirm.side_effect = refresh_while_dialog_is_open
        self.wall.end_selected()
        self.end.assert_called_once_with(4101, 100.0)
        prompt = self.confirm.call_args.args[1]
        self.assertIn("original.exe", prompt)
        self.assertIn("4101", prompt)
        self.assertEqual(self.confirm.call_args.kwargs["default"], "no")
        self.wall.status.config.assert_called_once_with(text="Ended original.exe")

    def test_cancelled_confirmation_never_calls_process_action(self):
        self.confirm.return_value = False
        self.wall.end_selected()
        self.end.assert_not_called()
        self.wall.status.config.assert_not_called()
        self.show_error.assert_not_called()

    def test_disappeared_selection_never_confirms_or_calls_process_action(self):
        self.wall.rows_by_key = {}
        self.wall.end_selected()
        self.confirm.assert_not_called()
        self.end.assert_not_called()

    def test_reused_pid_does_not_resolve_a_stale_selected_identity(self):
        replacement = process_row(4101, 200.0)
        self.wall.rows_by_key = {gui.process_key(replacement): replacement}
        self.assertIsNone(self.wall.selected_row())
        self.wall.end_selected()
        self.confirm.assert_not_called()
        self.end.assert_not_called()

    def test_action_error_is_shown_and_does_not_report_success(self):
        self.end.side_effect = gui.ProcessActionError("This PID now belongs to a different process")
        self.wall.end_selected()
        self.show_error.assert_called_once_with("Could not end process",
                                               "This PID now belongs to a different process",
                                               parent=self.wall.root)
        self.wall.status.config.assert_not_called()


class ConfirmedApplicationActionTests(unittest.TestCase):
    def setUp(self):
        self.row = process_row(4101, 100.0, "firefox.exe")
        self.wall = gui.DataWall.__new__(gui.DataWall)
        self.wall.root = mock.Mock()
        self.wall.status = mock.Mock()
        self.wall.selected_key = gui.process_key(self.row)
        self.wall.rows_by_key = {self.wall.selected_key: self.row}
        selected = runtime.ProcessTarget(pid=4101, created=100.0, name="firefox.exe")
        main = runtime.ProcessTarget(pid=4000, created=99.0, name="firefox.exe")
        sibling = runtime.ProcessTarget(pid=4102, created=101.0, name="firefox.exe")
        self.plan = runtime.ApplicationPlan(selected=selected, root=main, targets=(main, selected, sibling))
        self.capture = self.enterContext(mock.patch.object(gui, "capture_application", return_value=self.plan))
        self.end = self.enterContext(mock.patch.object(gui, "end_application", return_value="Ended Firefox and its children"))
        self.end_process = self.enterContext(mock.patch.object(gui, "end_process"))
        self.confirm = self.enterContext(mock.patch.object(gui.messagebox, "askyesno", return_value=True))
        self.show_error = self.enterContext(mock.patch.object(gui.messagebox, "showerror"))

    def test_captured_application_plan_survives_refresh_during_confirmation(self):
        ordering = []

        def capture(pid, created):
            ordering.append("capture")
            self.assertEqual((pid, created), (4101, 100.0))
            return self.plan

        def refresh_while_dialog_is_open(*args, **kwargs):
            ordering.append("confirm")
            self.capture.assert_called_once_with(4101, 100.0)
            replacement = process_row(5101, 200.0, "Spotify.exe")
            self.row["pid"] = 9999
            self.row["e"]["created"] = 999.0
            self.wall.selected_key = gui.process_key(replacement)
            self.wall.rows_by_key = {self.wall.selected_key: replacement}
            return True

        def end(plan):
            ordering.append("end")
            self.assertIs(plan, self.plan)
            return "Ended Firefox and its children"

        self.capture.side_effect = capture
        self.confirm.side_effect = refresh_while_dialog_is_open
        self.end.side_effect = end
        self.wall.end_selected_application()
        self.assertEqual(ordering, ["capture", "confirm", "end"])
        self.end.assert_called_once_with(self.plan)
        self.end_process.assert_not_called()
        title, prompt = self.confirm.call_args.args
        self.assertEqual(title, "End application?")
        self.assertIn("firefox.exe", prompt)
        self.assertIn("4000", prompt)
        self.assertIn("3 process(es)", prompt)
        self.assertEqual(self.confirm.call_args.kwargs["default"], "no")
        self.wall.status.config.assert_called_once_with(text="Ended Firefox and its children")

    def test_cancelled_confirmation_does_not_execute_the_captured_plan(self):
        self.confirm.return_value = False
        self.wall.end_selected_application()
        self.capture.assert_called_once_with(4101, 100.0)
        self.end.assert_not_called()
        self.end_process.assert_not_called()
        self.wall.status.config.assert_not_called()
        self.show_error.assert_not_called()

    def test_capture_error_is_reported_before_confirmation(self):
        self.capture.side_effect = gui.ProcessActionError("The selected PID belongs to a different process")
        self.wall.end_selected_application()
        self.confirm.assert_not_called()
        self.end.assert_not_called()
        self.end_process.assert_not_called()
        self.show_error.assert_called_once_with("Could not end application",
                                               "The selected PID belongs to a different process",
                                               parent=self.wall.root)
        self.wall.status.config.assert_not_called()

    def test_application_action_error_does_not_report_success_or_fall_back(self):
        self.end.side_effect = gui.ProcessActionError("A process in this application changed")
        self.wall.end_selected_application()
        self.capture.assert_called_once_with(4101, 100.0)
        self.end.assert_called_once_with(self.plan)
        self.end_process.assert_not_called()
        self.show_error.assert_called_once_with("Could not end application",
                                               "A process in this application changed",
                                               parent=self.wall.root)
        self.wall.status.config.assert_not_called()

    def test_stale_selection_cannot_capture_a_replacement_application(self):
        replacement = process_row(4101, 200.0, "firefox.exe")
        self.wall.rows_by_key = {gui.process_key(replacement): replacement}
        self.wall.end_selected_application()
        self.capture.assert_not_called()
        self.confirm.assert_not_called()
        self.end.assert_not_called()
        self.end_process.assert_not_called()


class IncrementalFrameTests(unittest.TestCase):
    def setUp(self):
        self.wall = gui.DataWall.__new__(gui.DataWall)
        self.wall.text = mock.Mock()
        self.wall.text.yview.return_value = (0.25, 0.75)
        self.wall.text.xview.return_value = (0.1, 0.9)
        self.wall.highlight_selection = mock.Mock()
        self.wall.frame_lines = None
        self.enterContext(mock.patch.object(gui, "hold_redraw", side_effect=lambda _: nullcontext()))

    @staticmethod
    def frame(*rows):
        return tuple(((row + "\n", ("rich_0",)),) for row in rows)

    def test_initial_frame_is_written_atomically_without_clearing(self):
        frame = self.frame("header", "sensor", "process")
        self.wall.apply_frame(frame)
        self.wall.text.delete.assert_not_called()
        self.wall.text.insert.assert_not_called()
        self.wall.text.replace.assert_called_once_with("1.0", "end-1c", "header\n", ("rich_0",),
                                                      "sensor\n", ("rich_0",), "process\n", ("rich_0",))
        self.assertEqual(self.wall.frame_lines, frame)
        self.wall.text.yview_moveto.assert_called_once_with(0.25)
        self.wall.text.xview_moveto.assert_called_once_with(0.1)

    def test_unchanged_frame_does_not_rewrite_text(self):
        frame = self.frame("unchanged", "process")
        self.wall.frame_lines = frame
        self.wall.apply_frame(frame)
        self.wall.text.replace.assert_not_called()
        self.wall.text.configure.assert_not_called()
        # Identity/selection can change independently of the visible text.
        self.wall.highlight_selection.assert_called_once_with()

    def test_one_changed_line_leaves_other_lines_untouched(self):
        self.wall.frame_lines = self.frame("header", "sensor 10", "process")
        self.wall.apply_frame(self.frame("header", "sensor 11", "process"))
        self.wall.text.replace.assert_called_once_with("2.0", "3.0", "sensor 11\n", ("rich_0",))
        self.wall.text.delete.assert_not_called()

    def test_new_row_is_inserted_at_its_position(self):
        self.wall.frame_lines = self.frame("header", "footer")
        self.wall.apply_frame(self.frame("header", "new process", "footer"))
        self.wall.text.replace.assert_called_once_with("2.0", "2.0", "new process\n", ("rich_0",))

    def test_removed_row_does_not_clear_the_rest_of_the_frame(self):
        self.wall.frame_lines = self.frame("header", "old process", "footer")
        self.wall.apply_frame(self.frame("header", "footer"))
        self.wall.text.replace.assert_called_once_with("2.0", "3.0", "", ())

    def test_separate_changes_are_applied_backwards(self):
        self.wall.frame_lines = self.frame("header", "old a", "separator", "old b", "footer")
        self.wall.apply_frame(self.frame("header", "new a", "separator", "new b", "footer"))
        self.assertEqual(self.wall.text.replace.call_args_list,
                         [mock.call("4.0", "5.0", "new b\n", ("rich_0",)),
                          mock.call("2.0", "3.0", "new a\n", ("rich_0",))])

    def test_color_change_is_not_mistaken_for_an_unchanged_line(self):
        self.wall.frame_lines = ((("hot\n", ("green",)),),)
        self.wall.apply_frame(((("hot\n", ("red",)),),))
        self.wall.text.replace.assert_called_once_with("1.0", "2.0", "hot\n", ("red",))


class RedrawBatchTests(unittest.TestCase):
    def setUp(self):
        self.widget = mock.Mock()
        self.widget.winfo_id.return_value = 1234
        self.user = mock.Mock()
        self.enterContext(mock.patch.object(gui.os, "name", "nt"))
        self.enterContext(mock.patch.object(gui.ctypes, "WinDLL", return_value=self.user, create=True))

    def test_hidden_window_is_never_enabled_or_made_visible(self):
        self.user.IsWindowVisible.return_value = False
        with gui.hold_redraw(self.widget):
            pass
        self.user.SendMessageW.assert_not_called()
        self.user.RedrawWindow.assert_not_called()

    def test_visible_window_is_repainted_once_after_batch(self):
        self.user.IsWindowVisible.return_value = True
        with gui.hold_redraw(self.widget):
            self.user.SendMessageW.assert_called_once_with(1234, 0x000B, 0, 0)
            self.user.RedrawWindow.assert_not_called()
        self.assertEqual(self.user.SendMessageW.call_args_list,
                         [mock.call(1234, 0x000B, 0, 0), mock.call(1234, 0x000B, 1, 0)])
        self.user.RedrawWindow.assert_called_once_with(1234, None, None, 0x0001)

    def test_failed_edit_still_reenables_painting(self):
        self.user.IsWindowVisible.return_value = True
        with self.assertRaisesRegex(ValueError, "failed edit"):
            with gui.hold_redraw(self.widget):
                raise ValueError("failed edit")
        self.user.SendMessageW.assert_called_with(1234, 0x000B, 1, 0)
        self.user.RedrawWindow.assert_called_once()


if __name__ == "__main__":
    unittest.main()
