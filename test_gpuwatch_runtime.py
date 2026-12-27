"""Desktop runtime regressions; fake sensors and mocked process actions only.

Run with: python -m unittest -v test_gpuwatch_runtime
"""
import json
import math
import ctypes
import threading
import types
import unittest
from dataclasses import FrozenInstanceError
from unittest import mock

import gpuwatch_runtime as runtime


class ProcessActionTests(unittest.TestCase):
    """No test may terminate an actual process on the user's computer."""

    def setUp(self):
        self.pid = 4213
        self.created = 1234.0
        self.process = mock.Mock()
        self.process.pid = self.pid
        self.process.create_time.return_value = self.created
        self.process.is_running.return_value = True
        self.process.name.return_value = "ordinary.exe"
        self.process.status.return_value = runtime.psutil.STATUS_RUNNING
        self.factory = self.enterContext(mock.patch.object(runtime.psutil, "Process", return_value=self.process))
        self.enterContext(mock.patch.object(runtime.os, "getpid", return_value=9876))
        self.critical = self.enterContext(mock.patch.object(runtime, "_is_critical_process", return_value=False))

    def assert_no_termination(self):
        self.process.terminate.assert_not_called()
        self.process.kill.assert_not_called()

    def test_ordinary_process_terminates_after_identity_validation(self):
        result = runtime.end_process(self.pid, self.created)
        self.assertIsInstance(result, str)
        self.assertTrue(result.strip())
        self.process.create_time.assert_called()
        self.process.is_running.assert_called()
        self.process.terminate.assert_called_once_with()
        self.process.wait.assert_called_once_with(timeout=2.0)
        self.process.kill.assert_not_called()

    def test_termination_timeout_reports_pending_instead_of_confirmed_exit(self):
        self.process.wait.side_effect = runtime.psutil.TimeoutExpired(2.0, self.pid)
        result = runtime.end_process(self.pid, self.created)
        self.assertIn("Termination requested", result)
        self.assertNotIn("Ended", result)
        self.process.terminate.assert_called_once_with()

    def test_exit_verification_denied_does_not_misreport_termination_as_failed(self):
        self.process.wait.side_effect = runtime.psutil.AccessDenied(self.pid)
        result = runtime.end_process(self.pid, self.created)
        self.assertIn("Termination requested", result)
        self.assertIn("could not confirm", result)
        self.process.terminate.assert_called_once_with()

    def test_unreadable_name_does_not_block_verified_noncritical_process(self):
        self.process.name.side_effect = runtime.psutil.AccessDenied(self.pid)
        result = runtime.end_process(self.pid, self.created)
        self.assertIn(str(self.pid), result)
        self.critical.assert_called()
        self.process.terminate.assert_called_once_with()

    def test_reused_pid_is_refused_before_termination(self):
        self.process.create_time.return_value = self.created + 1.0
        with self.assertRaises(runtime.ProcessActionError):
            runtime.end_process(self.pid, self.created)
        self.assert_no_termination()

    def test_exited_process_is_refused_before_termination(self):
        self.process.is_running.return_value = False
        with self.assertRaises(runtime.ProcessActionError):
            runtime.end_process(self.pid, self.created)
        self.assert_no_termination()

    def test_identity_change_during_validation_is_refused(self):
        self.process.create_time.side_effect = [self.created, self.created + 1.0]
        with self.assertRaises(runtime.ProcessActionError):
            runtime.end_process(self.pid, self.created)
        self.assert_no_termination()

    def test_process_exit_during_validation_is_refused(self):
        self.process.is_running.side_effect = [True, False]
        with self.assertRaises(runtime.ProcessActionError):
            runtime.end_process(self.pid, self.created)
        self.assert_no_termination()

    def test_system_and_current_pids_are_refused(self):
        for pid in (-1, 0, 4, 9876):
            with self.subTest(pid=pid):
                with self.assertRaises(runtime.ProcessActionError):
                    runtime.end_process(pid, self.created)
        self.assert_no_termination()

    def test_missing_and_nonfinite_creation_times_are_refused(self):
        for created in (None, math.nan, math.inf, -math.inf):
            with self.subTest(created=created):
                with self.assertRaises(runtime.ProcessActionError):
                    runtime.end_process(self.pid, created)
        self.assert_no_termination()

    def test_critical_windows_process_is_refused(self):
        self.process.name.return_value = "csrss.exe"
        with self.assertRaises(runtime.ProcessActionError):
            runtime.end_process(self.pid, self.created)
        self.assert_no_termination()

    def test_native_critical_process_flag_is_refused(self):
        self.critical.return_value = True
        with self.assertRaises(runtime.ProcessActionError):
            runtime.end_process(self.pid, self.created)
        self.assert_no_termination()

    def test_access_denied_is_a_readable_action_error(self):
        self.process.terminate.side_effect = runtime.psutil.AccessDenied(self.pid)
        with self.assertRaises(runtime.ProcessActionError) as caught:
            runtime.end_process(self.pid, self.created)
        self.assertTrue(str(caught.exception).strip())
        self.process.kill.assert_not_called()

    def test_process_disappearing_before_identity_check_is_a_readable_error(self):
        self.factory.side_effect = runtime.psutil.NoSuchProcess(self.pid)
        with self.assertRaises(runtime.ProcessActionError) as caught:
            runtime.end_process(self.pid, self.created)
        self.assertTrue(str(caught.exception).strip())
        self.assert_no_termination()


class ApplicationActionTests(unittest.TestCase):
    """A captured browser family is entirely mocked; no real process actions occur."""

    def setUp(self):
        self.calls = []
        self.processes = {}
        self.exe = r"C:\Apps\Firefox\firefox.exe"
        self.root = self.make_process(8100, 1000.0)
        self.selected = self.make_process(8101, 1001.0)
        self.sibling = self.make_process(8102, 1002.0)
        self.launcher = self.make_process(8200, 900.0, r"C:\Windows\explorer.exe", "explorer.exe")
        self.selected.parent.return_value = self.root
        self.root.parent.return_value = self.launcher
        self.root.children.return_value = [self.selected, self.sibling]
        self.enterContext(mock.patch.object(runtime.os, "getpid", return_value=99999))
        self.enterContext(mock.patch.object(runtime.psutil, "Process", side_effect=self.lookup))
        self.critical = self.enterContext(mock.patch.object(runtime, "_is_critical_process", return_value=False))
        self.wait = self.enterContext(mock.patch.object(runtime.psutil, "wait_procs",
                                                       side_effect=lambda processes, timeout: (list(processes), [])))

    def make_process(self, pid, created, exe=None, name="firefox.exe"):
        process = mock.Mock()
        process.pid = pid
        process.is_running.return_value = True
        process.create_time.return_value = created
        process.name.return_value = name
        process.exe.return_value = self.exe if exe is None else exe
        process.parent.return_value = None
        process.children.return_value = []
        process.terminate.side_effect = lambda: self.calls.append(pid)
        self.processes[pid] = process
        return process

    def lookup(self, pid):
        if pid not in self.processes:
            raise runtime.psutil.NoSuchProcess(pid)
        return self.processes[pid]

    def plan(self):
        return runtime.capture_application(self.selected.pid, 1001.0)

    def test_capture_ascends_same_executable_and_includes_root_descendants(self):
        plan = self.plan()
        self.assertEqual(plan.selected.pid, self.selected.pid)
        self.assertEqual(plan.root.pid, self.root.pid)
        self.assertEqual({target.pid for target in plan.targets}, {8100, 8101, 8102})
        self.root.children.assert_called_once_with(recursive=True)
        self.assertEqual(self.calls, [])

    def test_same_basename_in_different_directory_is_not_application_ancestor(self):
        self.root.exe.return_value = r"C:\Other\firefox.exe"
        plan = self.plan()
        self.assertEqual(plan.root.pid, self.selected.pid)
        self.assertEqual([target.pid for target in plan.targets], [self.selected.pid])
        self.assertEqual(self.calls, [])

    def test_unavailable_executable_stops_at_selected_process(self):
        self.selected.exe.side_effect = runtime.psutil.AccessDenied(self.selected.pid)
        plan = self.plan()
        self.assertEqual(plan.root.pid, self.selected.pid)
        self.selected.parent.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_plans_and_targets_are_immutable(self):
        plan = self.plan()
        with self.assertRaises(FrozenInstanceError):
            plan.root = plan.selected
        with self.assertRaises(FrozenInstanceError):
            plan.root.pid = 5

    def test_application_ends_root_first_and_waits_once_globally(self):
        plan = self.plan()
        result = runtime.end_application(plan)
        self.assertEqual(self.calls, [8100, 8101, 8102])
        self.wait.assert_called_once()
        self.assertEqual(self.wait.call_args.kwargs, {"timeout": 2.0})
        self.assertEqual([process.pid for process in self.wait.call_args.args[0]], [8100, 8101, 8102])
        self.assertIn("3 process(es) confirmed exited", result)
        self.launcher.terminate.assert_not_called()

    def test_already_exited_selected_child_does_not_block_current_application_root(self):
        plan = self.plan()
        del self.processes[self.selected.pid]
        result = runtime.end_application(plan)
        self.assertEqual(self.calls, [8100, 8102])
        self.assertIn("3 process(es) confirmed exited", result)
        self.selected.terminate.assert_not_called()

    def test_reused_child_pid_is_skipped_without_targeting_replacement(self):
        plan = self.plan()
        self.selected.create_time.return_value = 2001.0
        result = runtime.end_application(plan)
        self.assertEqual(self.calls, [8100, 8102])
        self.assertIn("Reused PID(s) skipped: 8101", result)
        self.selected.terminate.assert_not_called()

    def test_reused_root_identity_refuses_every_process_action(self):
        plan = self.plan()
        self.root.create_time.return_value = 2000.0
        with self.assertRaises(runtime.ProcessActionError):
            runtime.end_application(plan)
        self.assertEqual(self.calls, [])
        self.wait.assert_not_called()

    def test_root_identity_change_immediately_before_termination_refuses_action(self):
        plan = self.plan()
        self.root.create_time.side_effect = [1000.0, 2000.0]
        with self.assertRaises(runtime.ProcessActionError):
            runtime.end_application(plan)
        self.assertEqual(self.calls, [])

    def test_root_permission_failure_does_not_end_respawning_children(self):
        plan = self.plan()
        self.root.terminate.side_effect = runtime.psutil.AccessDenied(self.root.pid)
        with self.assertRaises(runtime.ProcessActionError):
            runtime.end_application(plan)
        self.selected.terminate.assert_not_called()
        self.sibling.terminate.assert_not_called()
        self.wait.assert_not_called()

    def test_child_permission_failure_reports_partial_result_and_continues(self):
        plan = self.plan()
        self.selected.terminate.side_effect = runtime.psutil.AccessDenied(self.selected.pid)
        result = runtime.end_application(plan)
        self.assertEqual(self.calls, [8100, 8102])
        self.assertIn("Permission/error prevented ending PID(s): 8101", result)
        self.assertIn("2 process(es) confirmed exited", result)

    def test_unverifiable_child_is_skipped_and_reported(self):
        plan = self.plan()
        self.selected.create_time.side_effect = runtime.psutil.AccessDenied(self.selected.pid)
        result = runtime.end_application(plan)
        self.assertEqual(self.calls, [8100, 8102])
        self.selected.terminate.assert_not_called()
        self.assertIn("Permission/error prevented ending PID(s): 8101", result)

    def test_critical_child_is_never_terminated_and_is_reported(self):
        plan = self.plan()
        self.critical.side_effect = lambda pid: pid == self.selected.pid
        result = runtime.end_application(plan)
        self.assertEqual(self.calls, [8100, 8102])
        self.selected.terminate.assert_not_called()
        self.assertIn("Protected/unverified PID(s) skipped: 8101", result)

    def test_pending_children_are_reported_after_one_global_wait(self):
        plan = self.plan()
        self.wait.side_effect = lambda processes, timeout: ([self.root], [self.selected, self.sibling])
        result = runtime.end_application(plan)
        self.assertIn("1 process(es) confirmed exited", result)
        self.assertIn("2 process(es); still running after 2 seconds", result)
        self.wait.assert_called_once()

    def test_invalid_plan_missing_identity_or_self_target_is_rejected(self):
        plan = self.plan()
        bad_created = runtime.ProcessTarget(8102, None, "firefox.exe", self.exe)
        self_target = runtime.ProcessTarget(99999, 1003.0, "gpuwatch.exe", self.exe)
        for invalid in (None, runtime.ApplicationPlan(plan.selected, plan.root, ()),
                        runtime.ApplicationPlan(plan.selected, plan.root, plan.targets + (bad_created,)),
                        runtime.ApplicationPlan(plan.selected, plan.root, plan.targets + (self_target,))):
            with self.subTest(plan=invalid):
                with self.assertRaises(runtime.ProcessActionError):
                    runtime.end_application(invalid)
        self.assertEqual(self.calls, [])


class SnapshotQueueTests(unittest.TestCase):
    def test_unread_old_frames_are_replaced_with_newest(self):
        worker = runtime.DashboardWorker(types.SimpleNamespace())
        for tick in range(100):
            worker._publish({"tick_n": tick})
        self.assertEqual(worker.snapshots.maxsize, 1)
        self.assertEqual(worker.snapshots.qsize(), 1)
        self.assertEqual(worker.snapshots.get_nowait()["tick_n"], 99)
        self.assertTrue(worker.snapshots.empty())


class DetachedSnapshotTests(unittest.TestCase):
    def make_state(self):
        row = {
            "pid": 4213, "eng": {"Compute": 55.0}, "pu": {"sm": 43},
            "local": 2048,
            "e": {"pid": 4213, "name": "ordinary.exe", "created": 1234.0,
                  "cmdline": ["ordinary.exe", "--model", "example.gguf"],
                  "stack": ["CUDA"], "proc": object()},
        }
        state = types.SimpleNamespace(
            gpu=types.SimpleNamespace(static={"name": b"Test GPU", "pci": {"bus": ctypes.c_uint32(1)}}),
            sample={"nvapi": {"therm": {0: 53}}, "clock": float("nan")},
            rows=[row], pcache=types.SimpleNamespace(lock=threading.RLock()),
            pdh=types.SimpleNamespace(err={"pmem_ded": "Counter unavailable"}),
            ai=types.SimpleNamespace(
                ollama=[{"name": "example", "details": {"family": "test"}}],
                lms=[], ollama_version="test", ollama_err=None, lms_err=None),
            adapter_mem={"test-luid": {"ded": 2048}}, luid_names={"test-luid": "Test GPU"},
            nv_luid="test-luid", ded_sum=2048, sh_sum=0,
            bogus=0, bogus_ded=0, sample_ms=5.0, tick_n=1, attribution_error=None,
        )
        backend = types.SimpleNamespace(psutil=mock.Mock())
        backend.psutil.virtual_memory.return_value = types.SimpleNamespace(used=4096, total=8192, percent=50.0)
        backend.psutil.cpu_percent.return_value = 9.0
        return state, backend

    def test_backend_updates_cannot_change_a_published_snapshot(self):
        state, backend = self.make_state()
        packet = runtime.snapshot_state(state, backend)
        state.rows[0]["e"]["cmdline"][2] = "replacement.gguf"
        state.rows[0]["e"]["stack"].append("DirectML")
        state.rows[0]["eng"]["Compute"] = 1.0
        state.rows[0]["pu"]["sm"] = 2
        state.sample["nvapi"]["therm"][0] = 80
        state.ai.ollama[0]["details"]["family"] = "changed"
        state.gpu.static["pci"]["bus"].value = 7
        state.adapter_mem["test-luid"]["ded"] = 0
        self.assertEqual(packet["rows"][0]["e"]["cmdline"][2], "example.gguf")
        self.assertEqual(packet["rows"][0]["e"]["stack"], ["CUDA"])
        self.assertEqual(packet["rows"][0]["eng"]["Compute"], 55.0)
        self.assertEqual(packet["rows"][0]["pu"]["sm"], 43)
        self.assertEqual(packet["sample"]["nvapi"]["therm"][0], 53)
        self.assertEqual(packet["ai"]["ollama"][0]["details"]["family"], "test")
        self.assertEqual(packet["static"]["pci"]["bus"], 1)
        self.assertEqual(packet["adapter_mem"]["test-luid"]["ded"], 2048)

    def test_consumer_changes_cannot_corrupt_monitoring_state(self):
        state, backend = self.make_state()
        packet = runtime.snapshot_state(state, backend)
        packet["rows"][0]["e"]["stack"].append("consumer change")
        packet["sample"]["nvapi"]["therm"][0] = 99
        packet["ai"]["ollama"].clear()
        self.assertEqual(state.rows[0]["e"]["stack"], ["CUDA"])
        self.assertEqual(state.sample["nvapi"]["therm"][0], 53)
        self.assertEqual(len(state.ai.ollama), 1)

    def test_native_and_missing_data_are_safe_to_send_to_the_gui(self):
        state, backend = self.make_state()
        packet = runtime.snapshot_state(state, backend)
        self.assertNotIn("proc", packet["rows"][0]["e"])
        self.assertEqual(packet["static"]["name"], "Test GPU")
        self.assertIsNone(packet["sample"]["clock"])
        self.assertEqual(packet["system"], {"ram_used": 4096, "ram_total": 8192,
                                             "ram_percent": 50.0, "cpu_percent": 9.0})
        json.dumps(packet, allow_nan=False)


class WorkerLifecycleTests(unittest.TestCase):
    def make_backend(self):
        backend = types.SimpleNamespace(
            nv=mock.Mock(), Gpu=mock.Mock(), Pdh=mock.Mock(),
            ProcCache=mock.Mock(), AiServers=mock.Mock(), State=mock.Mock(),
            psutil=mock.Mock(), IS_ADMIN=False,
        )
        backend.nv.nvmlDeviceGetCount.return_value = 1
        return backend

    def run_to_error(self, backend):
        worker = runtime.DashboardWorker(backend)
        worker.start()
        try:
            packet = worker.snapshots.get(timeout=3.0)
        finally:
            worker.close()
            worker.join(timeout=3.0)
        self.assertFalse(worker.is_alive(), "Worker must finish cleanup after a fatal error")
        self.assertTrue(packet.get("fatal"))
        self.assertTrue(packet.get("error"))
        return packet

    def test_no_gpu_publishes_fatal_error_and_shuts_down_initialized_nvml(self):
        backend = self.make_backend()
        backend.nv.nvmlDeviceGetCount.return_value = 0
        backend.Gpu.side_effect = RuntimeError("No supported NVIDIA GPU")
        packet = self.run_to_error(backend)
        self.assertIn("GPU", packet["error"])
        backend.nv.nvmlInit.assert_called_once_with()
        backend.nv.nvmlShutdown.assert_called_once_with()
        backend.Pdh.assert_not_called()
        backend.ProcCache.assert_not_called()
        backend.AiServers.assert_not_called()

    def test_nvml_init_failure_does_not_shutdown_uninitialized_nvml(self):
        backend = self.make_backend()
        backend.nv.nvmlInit.side_effect = RuntimeError("Driver unavailable")
        packet = self.run_to_error(backend)
        self.assertIn("Driver unavailable", packet["error"])
        backend.nv.nvmlShutdown.assert_not_called()
        backend.Gpu.assert_not_called()

    def test_partial_initialization_failure_closes_every_created_resource(self):
        backend = self.make_backend()
        backend.State.side_effect = RuntimeError("setup failure")
        packet = self.run_to_error(backend)
        self.assertIn("setup failure", packet["error"])
        backend.ProcCache.return_value.close.assert_called_once()
        backend.AiServers.return_value.close.assert_called_once()
        backend.Pdh.return_value.close.assert_called_once()
        backend.nv.nvmlShutdown.assert_called_once_with()

    def test_cleanup_failure_does_not_hide_original_error_or_skip_other_resources(self):
        backend = self.make_backend()
        backend.State.side_effect = RuntimeError("original setup failure")
        backend.ProcCache.return_value.close.side_effect = RuntimeError("secondary cleanup failure")
        packet = self.run_to_error(backend)
        self.assertIn("original setup failure", packet["error"])
        self.assertNotIn("secondary cleanup failure", packet["error"])
        backend.AiServers.return_value.close.assert_called_once()
        backend.Pdh.return_value.close.assert_called_once()
        backend.nv.nvmlShutdown.assert_called_once_with()

    def test_close_cancels_priming_without_publishing_or_sampling(self):
        backend = self.make_backend()
        priming = threading.Event()
        backend.Pdh.return_value.collect.side_effect = lambda: priming.set()
        worker = runtime.DashboardWorker(backend)
        worker.start()
        try:
            self.assertTrue(priming.wait(timeout=3.0), "Worker should reach PDH priming")
        finally:
            worker.close()
            worker.join(timeout=3.0)
        self.assertFalse(worker.is_alive())
        self.assertTrue(worker.snapshots.empty())
        backend.State.return_value.tick.assert_not_called()
        backend.ProcCache.return_value.close.assert_called_once()
        backend.AiServers.return_value.close.assert_called_once()
        backend.Pdh.return_value.close.assert_called_once()
        backend.nv.nvmlShutdown.assert_called_once_with()


if __name__ == "__main__":
    unittest.main()
