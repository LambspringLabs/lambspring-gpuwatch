"""No live process lookups, process changes, or Explorer launches."""

import ctypes
import socket
import unittest
from collections import OrderedDict
from types import SimpleNamespace
from unittest import mock

import gpuwatch_actions as actions


class ActionTests(unittest.TestCase):
    pid = 8137
    created = 1700000000.0
    stamp = 133444736000000000
    handle = 0x123456789

    def setUp(self):
        self.kernel = mock.Mock()
        self.enterContext(mock.patch.object(actions, "_kernel", return_value=self.kernel))
        self.enterContext(mock.patch.object(actions, "_eco_history", OrderedDict()))
        self.enterContext(mock.patch.object(actions.os, "getpid", return_value=9234))
        self.enterContext(mock.patch.object(actions.os, "getppid", return_value=9123))
        self.enterContext(mock.patch.object(actions.sys, "frozen", False, create=True))
        self.enterContext(mock.patch.object(actions.psutil, "cpu_count", return_value=16))
        self.launch = self.enterContext(mock.patch.object(actions.subprocess, "Popen"))
        self.isfile = self.enterContext(mock.patch.object(actions.os.path, "isfile", return_value=True))
        self.process = mock.Mock(pid=self.pid)
        self.lookup = self.enterContext(mock.patch.object(actions.psutil, "Process", return_value=self.process))
        self.process.name.return_value = "viewer.exe"
        self.process.exe.return_value = r"C:\Program Files\Viewer\viewer.exe"
        self.process.cmdline.return_value = ["viewer.exe", "--title", "sample window"]
        self.process.create_time.return_value = self.created
        self.process.is_running.return_value = True
        self.process.parent.return_value = None
        self.process.children.return_value = []
        self.process.net_connections.return_value = []
        self.process.cpu_affinity.return_value = [0, 2, 4]
        self.process.memory_info.return_value = SimpleNamespace(private=1024, rss=4096, num_page_faults=123)
        self.process.io_counters.return_value = SimpleNamespace(read_bytes=8192, write_bytes=200, other_bytes=0)
        self.process.cpu_times.return_value = SimpleNamespace(system=4.25)
        self.kernel.OpenProcess.return_value = self.handle
        self.kernel.GetProcessTimes.side_effect = self.times
        self.kernel.IsProcessCritical.side_effect = self.critical
        self.kernel.QueryFullProcessImageNameW.side_effect = self.image
        self.kernel.GetPriorityClass.return_value = 0x20
        self.kernel.GetDriveTypeW.return_value = 3
        self.kernel.GetProcessAffinityMask.side_effect = self.affinity_mask
        self.kernel.GetProcessInformation.side_effect = self.read_policy
        self.kernel.SetProcessInformation.side_effect = self.write_policy
        self.policy = (4, 4)
        self.image_path = self.process.exe.return_value
        self.protected = False
        self.current_stamp = self.stamp
        self.ticks = (0, 0)

    def times(self, handle, creation, exited, kernel, user):
        self.assertEqual(handle, self.handle)
        creation._obj.value = self.current_stamp
        kernel._obj.value, user._obj.value = self.ticks
        return True

    def affinity_mask(self, handle, mask, system):
        mask._obj.value, system._obj.value = 0x15, 0xffff
        return True

    def critical(self, handle, flag):
        self.assertEqual(handle, self.handle)
        flag._obj.value = self.protected
        return True

    def image(self, handle, flags, buf, size):
        self.assertEqual(handle, self.handle)
        buf.value = self.image_path
        return True

    def read_policy(self, handle, kind, state, size):
        self.assertEqual((handle, kind, size), (self.handle, 4, 12))
        self.assertEqual(state._obj.Version, 1)
        state._obj.ControlMask, state._obj.StateMask = self.policy
        return True

    def write_policy(self, handle, kind, state, size):
        self.assertEqual((handle, kind, size), (self.handle, 4, 12))
        self.assertEqual(state._obj.Version, 1)
        self.policy = (state._obj.ControlMask, state._obj.StateMask)
        return True

    def assert_no_changes(self):
        self.kernel.TerminateProcess.assert_not_called()
        self.process.terminate.assert_not_called()
        self.kernel.SetPriorityClass.assert_not_called()
        self.kernel.SetProcessInformation.assert_not_called()

    def reject_changes(self, pid, created):
        for change, rest in ((actions.end_process, ()), (actions.set_process_priority, (0x20,)),
                             (actions.set_process_eco_qos, (True,))):
            with self.subTest(action=change.__name__, pid=pid, created=created):
                with self.assertRaises(actions.ProcessActionError):
                    change(pid, created, *rest)
        self.assert_no_changes()

    def test_invalid_identities_never_open_process(self):
        for created in (None, True, 0, -1.0, float("inf"), float("nan"), 1 << 100, "1700000000"):
            self.reject_changes(self.pid, created)
        for pid in (-1, 0, 4, 9234, 2**32 + 5, False, "42"):
            self.reject_changes(pid, self.created)
        self.kernel.OpenProcess.assert_not_called()

    def test_frozen_same_executable_bootloader_protected(self):
        actions.sys.frozen = True
        self.process.exe.return_value = actions.sys.executable
        self.reject_changes(9123, self.created)
        self.process.exe.return_value = r"C:\Other\launcher.exe"
        self.assertTrue(actions.action_availability(9123, self.created)["priority"])

    def test_protected_image_or_critical_or_unverifiable_rejects_every_change(self):
        self.image_path = r"C:\Windows\System32\CSRSS.EXE"
        self.reject_changes(self.pid, self.stamp)
        self.image_path = self.process.exe.return_value
        self.protected = True
        self.reject_changes(self.pid, self.stamp)
        self.protected = False
        self.kernel.IsProcessCritical.side_effect = None
        self.kernel.IsProcessCritical.return_value = False
        self.reject_changes(self.pid, self.created)
        self.assertEqual(self.kernel.OpenProcess.call_count, self.kernel.CloseHandle.call_count)

    def test_access_denied_or_protected_process_unavailable(self):
        self.kernel.OpenProcess.return_value = None
        self.reject_changes(self.pid, self.stamp)
        available = actions.action_availability(self.pid, self.stamp)
        self.assertFalse(available["priority"] or available["eco"] or available["end"])
        self.assertTrue(available["reason"])
        self.assertEqual(actions.process_policy(self.pid, self.stamp), (None, None))
        self.kernel.CloseHandle.assert_not_called()

    def test_double_rounded_psutil_time_and_exact_native_time(self):
        stamp = self.current_stamp = 134427393183811031
        observed = self.process.create_time.return_value = float(stamp - 116444736000000000) / 10_000_000
        self.assertNotEqual(observed, actions.filetime_to_unix(stamp))
        self.assertEqual(actions.get_process_priority(self.pid, observed), 0x20)
        self.assertEqual(actions.capture_application(self.pid, stamp).selected.created, stamp)
        self.current_stamp += 1
        self.reject_changes(self.pid, stamp)

    def test_exact_filetime_rejects_float_collision(self):
        self.assertEqual(actions.filetime_to_unix(self.stamp + 1), self.created)
        self.current_stamp = self.stamp + 1
        self.reject_changes(self.pid, self.stamp)
        self.assertEqual(actions.process_policy(self.pid, self.stamp), (None, None))
        self.assertEqual(actions.process_policy(self.pid, self.created), (0x20, "System managed"))

    def test_identity_rechecked_immediately_before_set(self):
        def replace(*args):
            self.current_stamp += 1
            return self.image(*args)
        self.kernel.QueryFullProcessImageNameW.side_effect = replace
        with self.assertRaisesRegex(actions.ProcessActionError, "different process"):
            actions.set_process_priority(self.pid, self.stamp, 0x20)
        self.assert_no_changes()
        self.kernel.CloseHandle.assert_called_once_with(self.handle)

    def test_native_termination_pins_handle_before_wait(self):
        result = actions.end_process(self.pid, self.stamp)
        self.assertIn("Ended", result)
        self.kernel.OpenProcess.assert_called_with(0x1001, False, self.pid)
        self.kernel.TerminateProcess.assert_called_once_with(self.handle, 1)
        self.process.wait.assert_called_once_with(timeout=2.0)
        self.assertEqual(self.kernel.OpenProcess.call_count, self.kernel.CloseHandle.call_count)

    def test_application_capture_keeps_exact_selected_identity(self):
        self.process.children.return_value = [self.process]
        plan = actions.capture_application(self.pid, self.stamp)
        self.assertEqual(plan.selected.created, self.stamp)
        self.assertEqual(plan.targets, (plan.selected,))
        self.current_stamp += 1
        with self.assertRaises(actions.ProcessActionError):
            actions.end_application(plan)
        self.assert_no_changes()

    def test_priority_changes_require_minimum_access_and_readback(self):
        self.assertEqual(set(actions.PRIORITY_CLASSES.values()), {0x40, 0x4000, 0x20, 0x8000, 0x80})
        for label, value in actions.PRIORITY_CLASSES.items():
            self.kernel.GetPriorityClass.return_value = value
            self.assertIn(label, actions.set_process_priority(self.pid, self.created, value))
            self.assertIn(label, actions.set_process_priority(self.pid, self.created, label))
            self.kernel.OpenProcess.assert_called_with(0x1200, False, self.pid)
            self.kernel.SetPriorityClass.assert_called_with(self.handle, value)
            self.kernel.GetPriorityClass.assert_called_with(self.handle)
        with self.assertRaisesRegex(actions.ProcessActionError, "confirm"):
            actions.set_process_priority(self.pid, self.stamp, 0x20)
        self.assertEqual(self.kernel.OpenProcess.call_count, self.kernel.CloseHandle.call_count)

    def test_realtime_and_unknown_priority_classes_are_rejected(self):
        for invalid in (0x100, None, 8, "Realtime", 32.0):
            with self.assertRaises(actions.ProcessActionError):
                actions.set_process_priority(self.pid, self.created, invalid)
        self.assert_no_changes()

    def test_eco_toggle_preserves_other_bits_and_undo_restores_system_control(self):
        self.assertEqual(ctypes.sizeof(actions.PROCESS_POWER_THROTTLING_STATE), 12)
        self.assertEqual(actions.get_process_eco_qos(self.pid, self.stamp), "System managed")
        self.kernel.OpenProcess.assert_called_once_with(0x1000, False, self.pid)
        actions.set_process_eco_qos(self.pid, self.stamp, True)
        self.assertEqual(self.policy, (5, 5))
        self.policy = (5, 1)  # independent timer policy changed after the first click
        self.assertEqual(actions.get_process_eco_qos(self.pid, self.stamp), "Enabled")
        actions.set_process_eco_qos(self.pid, self.created, False)
        self.assertEqual(self.policy, (4, 0))
        self.assertEqual(actions.get_process_eco_qos(self.pid, self.stamp), "System managed")
        self.assertFalse(actions._eco_history)
        self.kernel.SetPriorityClass.assert_not_called()

    def test_previous_eco_policy_does_not_follow_reused_pid(self):
        actions.set_process_eco_qos(self.pid, self.stamp, True)
        self.current_stamp += 1
        actions.set_process_eco_qos(self.pid, self.current_stamp, False)
        self.assertEqual(self.policy, (5, 4))
        self.assertEqual(actions.get_process_eco_qos(self.pid, self.current_stamp), "Disabled")

    def test_unsupported_eco_api_disables_only_eco(self):
        self.kernel.GetProcessInformation = None
        self.kernel.SetProcessInformation = None
        available = actions.action_availability(self.pid, self.stamp)
        self.assertFalse(available["eco"])
        self.assertTrue(available["priority"] and available["end"])
        self.assertEqual(actions.process_policy(self.pid, self.created), (0x20, None))
        with self.assertRaises(actions.ProcessActionError):
            actions.set_process_eco_qos(self.pid, self.stamp, True)

    def test_eco_failed_readback_does_not_report_success(self):
        self.kernel.SetProcessInformation.side_effect = None
        self.kernel.SetProcessInformation.return_value = True
        with self.assertRaisesRegex(actions.ProcessActionError, "confirm"):
            actions.set_process_eco_qos(self.pid, self.created, True)
        self.assertFalse(actions._eco_history)

    def test_full_quoted_command_and_executable_revalidate_identity(self):
        self.assertEqual(actions.get_process_command_line(self.pid, self.stamp),
                         'viewer.exe --title "sample window"')
        self.assertEqual(actions.get_process_executable(self.pid, self.stamp), self.image_path)
        self.process.create_time.side_effect = [self.created, self.created + 1]
        with self.assertRaises(actions.ProcessActionError):
            actions.get_process_command_line(self.pid, self.stamp)

    def test_open_location_uses_windows_explorer_without_a_shell(self):
        def directory(buf, length):
            buf.value = r"C:\Windows"
            return len(buf.value)
        self.kernel.GetWindowsDirectoryW.side_effect = directory
        actions.open_file_location(self.image_path)
        self.launch.assert_called_once_with([r"C:\Windows\explorer.exe", "/select,", self.image_path])
        for path in ("viewer.exe", None, r'C:\Viewer"bad.exe'):
            with self.assertRaises(actions.ProcessActionError):
                actions.open_file_location(path)
        self.assertEqual(self.launch.call_count, 1)

    def test_unc_device_stream_and_nonlocal_paths_do_not_probe_files(self):
        for path in (r"\\files\share\app.exe", r"\\?\C:\app.exe", r"\\.\pipe\name",
                     r"C:\bin\sample.exe:stream", r"C:\CON.txt", r"C:\a\..\app.exe",
                     r"C:\bin\file?.exe", "C:\\bin\\bad\0.exe", r"C:\bin\file.exe "):
            with self.subTest(path=path), self.assertRaises(actions.ProcessActionError):
                actions.open_file_location(path)
        self.kernel.GetDriveTypeW.assert_not_called()
        self.kernel.GetDriveTypeW.return_value = 4
        with self.assertRaises(actions.ProcessActionError):
            actions.open_file_location(r"X:\apps\app.exe")
        self.isfile.assert_not_called()
        self.launch.assert_not_called()

    def test_network_protocol_and_missing_data(self):
        self.process.net_connections.return_value = [
            SimpleNamespace(laddr=("::", 42), type=socket.SOCK_STREAM, status="LISTEN"),
            SimpleNamespace(laddr=("127.0.0.1", 340), raddr=("127.0.0.1", 821), type=socket.SOCK_STREAM,
                            status="ESTABLISHED"),
            SimpleNamespace(laddr=("0.0.0.0", 123), type=socket.SOCK_DGRAM),
        ]
        groups = actions._endpoints(self.process)
        self.assertEqual(groups["TCP listeners"], "[::]:42")
        self.assertEqual(groups["TCP established"], "127.0.0.1:340 -> 127.0.0.1:821")
        self.assertEqual(groups["UDP bindings"], "0.0.0.0:123")
        self.process.net_connections.side_effect = actions.psutil.AccessDenied(self.pid)
        self.assertEqual(set(actions._endpoints(self.process).values()), {"-"})

    @mock.patch("cpuwatch_processes.process_modules", return_value=("nvcuda.dll", "coreclr.dll"))
    def test_details_are_plain_text_and_distinguish_gpu_and_private_commit(self, modules):
        row = {"pid": self.pid, "e": {"created": self.created}, "commit": 16384,
               "local": 2**63, "ded": 30000, "bogus": True, "ded_bad": True, "eng": {"3D": 1.5}}
        def advance(seconds):
            self.ticks = (500000, 1000000)
        with mock.patch.object(actions.time, "perf_counter_ns", side_effect=[0, 125000000]), \
                mock.patch.object(actions.time, "sleep", side_effect=advance):
            details = actions.inspect_process_details(self.pid, self.created, row)
        self.assertTrue(all(isinstance(v, str) for group in details.values() for v in group.values()))
        self.assertEqual(details["Memory"]["Private commit"], "1 KiB")
        self.assertEqual(details["Memory"]["Private working set"], "-")
        self.assertEqual(details["GPU"]["GPU commit"], "16 KiB")
        self.assertEqual(details["GPU"]["Resident VRAM"], "Invalid counter")
        self.assertEqual(details["GPU"]["Dedicated"], "Invalid counter")
        self.assertEqual(details["GPU"]["Engine 3D"], "1.5%")
        self.assertEqual(details["CPU"]["Core equivalent"], "120.00%")
        self.assertEqual(details["CPU"]["Kernel CPU"], "2.50%")
        self.assertEqual(details["CPU"]["Machine CPU"], "7.50%")
        self.assertEqual(details["CPU"]["Affinity mask"], "0x15")
        self.assertEqual(details["CPU"]["Affinity"], "0, 2, 4")
        self.assertEqual(details["Activity"]["Read total"], "8 KiB")
        self.assertIn(".NET", details["Libraries"]["Runtime"])
        self.assertIn("nvcuda.dll", details["Libraries"]["Runtime and GPU libraries"])
        modules.assert_called_once_with(self.pid, self.created, None)

    @mock.patch("cpuwatch_processes.process_modules", return_value=())
    def test_cpu_details_keep_exact_timestamp_and_zero_values(self, modules):
        row = {"pid": self.pid, "created": self.created, "filetime": self.stamp, "mem": 2048,
               "commit": 8192, "core_cpu": 250, "faults": 0, "threads": 5, "handles": 0}
        details = actions.inspect_process_details(self.pid, self.stamp, row)
        self.assertNotIn("GPU", details)
        self.assertEqual(details["CPU"]["Core equivalent"], "250.00%")
        self.assertEqual(details["Activity"]["Page faults"], "0")
        self.assertEqual(details["Activity"]["Handles"], "0")
        self.assertEqual(details["Memory"]["Private working set"], "2 KiB")
        self.assertEqual(details["Memory"]["Private commit"], "8 KiB")
        modules.assert_called_once_with(self.pid, self.created, self.stamp)

    def test_stale_row_or_identity_change_suppresses_entire_details_response(self):
        with self.assertRaises(actions.ProcessActionError):
            actions.inspect_process_details(self.pid, self.stamp, {"filetime": self.stamp + 1})
        self.lookup.assert_not_called()
        self.process.create_time.side_effect = [self.created, self.created + 1]
        with mock.patch.object(actions, "_collect_details", return_value={"Identity": {"PID": str(self.pid)}}):
            with self.assertRaises(actions.ProcessActionError):
                actions.inspect_process_details(self.pid, self.created, {"pid": self.pid})


if __name__ == "__main__":
    unittest.main()
