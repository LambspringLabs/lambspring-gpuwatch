"""Verified, synchronous process actions. The UI runs these on its action worker.

CPUWatch identities use the exact integer Windows FILETIME. Older GPU snapshots
use psutil's Unix seconds. Always compare in the caller's original precision.
"""
import ctypes
import datetime
import ntpath
import os
import re
import socket
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache

import psutil

from gpuwatch_shared import filetime_to_unix, matches_filetime, hb, pct, runtime_labels


class ProcessActionError(RuntimeError):
    """The requested process action could not be verified or completed."""


PROTECTED_NAMES = {"system", "registry", "secure system", "smss.exe", "csrss.exe", "wininit.exe",
                   "winlogon.exe", "services.exe", "lsass.exe"}


PRIORITY_CLASSES = {"Idle": 0x40, "Below Normal": 0x4000, "Normal": 0x20,
                    "Above Normal": 0x8000, "High": 0x80}
_QUERY = 0x1000  # PROCESS_QUERY_LIMITED_INFORMATION
_SET = 0x0200    # PROCESS_SET_INFORMATION
_TERMINATE = 0x0001
_EPOCH = 116444736000000000
_POWER_THROTTLING = 4
_EXECUTION_SPEED = 0x1
_PROTECTED = "This is a protected Windows process. No changes are allowed."
_STALE = "This PID now belongs to a different process. Refresh and select it again."


class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [("Version", ctypes.c_uint32), ("ControlMask", ctypes.c_uint32),
                ("StateMask", ctypes.c_uint32)]


@lru_cache(maxsize=1)
def _kernel():
    """Bind lazily, including the optional process information APIs."""
    if os.name != "nt":
        raise ProcessActionError("Windows process controls are unavailable.")
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    handle, dword, boolean = ctypes.c_void_p, ctypes.c_uint32, ctypes.c_int
    signatures = {
        "OpenProcess": (handle, [dword, boolean, dword]),
        "CloseHandle": (boolean, [handle]),
        "GetProcessTimes": (boolean, [handle] + [ctypes.POINTER(ctypes.c_uint64)] * 4),
        "IsProcessCritical": (boolean, [handle, ctypes.POINTER(boolean)]),
        "QueryFullProcessImageNameW": (boolean, [handle, dword, ctypes.c_wchar_p, ctypes.POINTER(dword)]),
        "TerminateProcess": (boolean, [handle, dword]),
        "GetPriorityClass": (dword, [handle]),
        "SetPriorityClass": (boolean, [handle, dword]),
        "GetProcessInformation": (boolean, [handle, dword, ctypes.c_void_p, dword]),
        "SetProcessInformation": (boolean, [handle, dword, ctypes.c_void_p, dword]),
        "GetWindowsDirectoryW": (dword, [ctypes.c_wchar_p, dword]),
        "GetDriveTypeW": (dword, [ctypes.c_wchar_p]),
        "GetProcessAffinityMask": (boolean, [handle] + [ctypes.POINTER(ctypes.c_size_t)] * 2),
        "K32GetProcessMemoryInfo": (boolean, [handle, ctypes.c_void_p, dword]),
    }
    for name, (result, args) in signatures.items():
        function = getattr(kernel, name, None)
        if function is not None:
            function.restype, function.argtypes = result, args
    return kernel


def _unix(created):
    if isinstance(created, int) and created > _EPOCH:
        return filetime_to_unix(created)
    return created


def _bootloader(pid):
    if not getattr(sys, "frozen", False) or pid != os.getppid():
        return False
    try:
        parent = psutil.Process(pid)
        return (parent.create_time() <= psutil.Process(os.getpid()).create_time()
                and _same_executable(parent.exe(), sys.executable))
    except (OSError, psutil.Error) as exc:
        raise ProcessActionError("Cannot verify the monitor's launcher.") from exc


def _validate_identity(pid, created, *, protect=True):
    if isinstance(pid, bool) or not isinstance(pid, int) or not 0 < pid <= 0xffffffff:
        raise ProcessActionError("Select a valid process.")
    if (isinstance(created, bool) or not isinstance(created, (int, float))
            or not 0 < created <= 0x7fffffffffffffff or created == _EPOCH):
        raise ProcessActionError("Creation time unavailable. Refresh the process list.")
    if protect:
        if pid <= 4:
            raise ProcessActionError(_PROTECTED)
        if pid == os.getpid() or _bootloader(pid):
            raise ProcessActionError("GPUWatch cannot change itself or its launcher.")


@contextmanager
def _open_process(pid, rights=0):
    kernel = _kernel()
    handle = kernel.OpenProcess(_QUERY | rights, False, pid)
    if not handle:
        raise ProcessActionError("Cannot open this process. It may be protected or have exited.")
    try:
        yield handle
    finally:
        kernel.CloseHandle(handle)


def _verified_times(handle, created):
    creation, exit_time, system, user = (ctypes.c_uint64() for _ in range(4))
    if not _kernel().GetProcessTimes(handle, ctypes.byref(creation), ctypes.byref(exit_time),
                                     ctypes.byref(system), ctypes.byref(user)):
        raise ProcessActionError("Windows could not verify the process creation time.")
    if exit_time.value:
        raise ProcessActionError("This process has already exited.")
    actual = creation.value
    if actual <= _EPOCH or not matches_filetime(actual, created):
        raise _StaleProcessError(_STALE)
    return actual, system.value, user.value


def _verify_time(handle, created):
    return _verified_times(handle, created)[0]


def _critical_flag(handle):
    critical = ctypes.c_int()
    check = getattr(_kernel(), "IsProcessCritical", None)
    if check is None or not check(handle, ctypes.byref(critical)):
        raise ProcessActionError("Windows could not verify whether this process is protected.")
    return bool(critical.value)


def _is_critical_process(pid):
    with _open_process(pid) as handle:
        return _critical_flag(handle)


def _check_protection(handle):
    if _critical_flag(handle):
        raise ProcessActionError(_PROTECTED)
    size = ctypes.c_uint32(32768)
    image = ctypes.create_unicode_buffer(size.value)
    if not _kernel().QueryFullProcessImageNameW(handle, 0, image, ctypes.byref(size)) or not image.value:
        raise ProcessActionError("Windows could not verify this process's executable.")
    if ntpath.basename(image.value).casefold() in PROTECTED_NAMES:
        raise ProcessActionError(_PROTECTED)


@contextmanager
def _verified_handle(pid, created, rights=0):
    """Pin the exact target through verification, mutation and readback."""
    _validate_identity(pid, created, protect=bool(rights))
    with _open_process(pid, rights) as handle:
        _verify_time(handle, created)
        if rights:
            _check_protection(handle)
        yield handle


class _StaleProcessError(ProcessActionError):
    pass


def _current_process(pid, created, *, protect=True, _critical=None):
    _validate_identity(pid, created, protect=protect)
    process = psutil.Process(pid)
    if not process.is_running():
        raise psutil.NoSuchProcess(pid)
    observed = process.create_time()
    if isinstance(created, int) and created > _EPOCH:
        if not matches_filetime(created, observed):
            raise _StaleProcessError(_STALE)
        with _verified_handle(pid, created):
            pass  # psutil's float cannot resolve adjacent FILETIME ticks
    elif observed != created:
        raise _StaleProcessError(_STALE)
    try:
        name = process.name()
    except psutil.AccessDenied:
        name = f"process {pid}"
    if protect and (name.casefold() in PROTECTED_NAMES or (_critical or _is_critical_process)(pid)):
        raise ProcessActionError(_PROTECTED)
    return process, name


def _process_action_error(exc):
    if isinstance(exc, psutil.NoSuchProcess):
        return ProcessActionError("This process has already exited. Refresh the process list.")
    if isinstance(exc, psutil.AccessDenied):
        return ProcessActionError("Windows denied access to this process.")
    return ProcessActionError("Windows could not verify the selected process.")


def _terminate_verified(process, created):
    with _verified_handle(process.pid, created, _TERMINATE) as handle:
        _verify_time(handle, created)
        if not _kernel().TerminateProcess(handle, 1):
            raise ProcessActionError("Windows could not terminate this process.")


def end_process(pid, created, *, _critical=None, _terminate=None):
    """End the selected process and distinguish confirmed exit from pending termination."""
    try:
        process, name = _current_process(pid, created, _critical=_critical)
        _current_process(pid, created, _critical=_critical)
        (_terminate or _terminate_verified)(process, created)
        try:
            process.wait(timeout=2.0)
        except psutil.NoSuchProcess:
            pass
        except psutil.TimeoutExpired:
            return f"Termination requested for {name} (PID {pid}); Windows has not confirmed exit yet."
        except psutil.Error:
            return f"Termination requested for {name} (PID {pid}); Windows could not confirm exit."
        return f"Ended {name} (PID {pid})."
    except psutil.Error as exc:
        raise _process_action_error(exc) from exc


@dataclass(frozen=True)
class ProcessTarget:
    pid: int
    created: float | int
    name: str
    exe: str | None = None


@dataclass(frozen=True)
class ApplicationPlan:
    selected: ProcessTarget
    root: ProcessTarget
    targets: tuple[ProcessTarget, ...]


def _exe_path(process):
    try:
        return process.exe() or None
    except psutil.AccessDenied:
        return None


def _same_executable(left, right):
    return bool(left and right and os.path.normcase(os.path.normpath(left)) == os.path.normcase(os.path.normpath(right)))


def _target(process, created=None):
    if created is None:
        created = process.create_time()
    _validate_identity(process.pid, created)
    try:
        name = process.name()
    except psutil.AccessDenied:
        name = f"process {process.pid}"
    return ProcessTarget(process.pid, created, name, _exe_path(process))


def capture_application(pid, created, *, _critical=None):
    """Capture the selected application subtree without changing any processes."""
    try:
        selected_process, _ = _current_process(pid, created, _critical=_critical)
        selected = _target(selected_process, created)
        root, root_process = selected, selected_process
        seen = {selected.pid}
        while root.exe:
            try:
                parent = root_process.parent()
                if parent is None or parent.pid in seen:
                    break
                parent_exe = _exe_path(parent)
                if not _same_executable(root.exe, parent_exe):
                    break
                parent_target = _target(parent)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                break
            seen.add(parent.pid)
            root, root_process = parent_target, parent
        _current_process(root.pid, root.created, _critical=_critical)
        targets = {root.pid: root, selected.pid: selected}
        for child in root_process.children(recursive=True):
            try:
                target = _target(child)
            except psutil.NoSuchProcess:
                continue
            targets.setdefault(target.pid, target)
        # The root must remain the captured instance while the plan is assembled.
        _current_process(root.pid, root.created, _critical=_critical)
        if root.pid != selected.pid:
            _current_process(pid, created, _critical=_critical)
        return ApplicationPlan(selected, root, (root,) + tuple(targets[p] for p in sorted(targets) if p != root.pid))
    except psutil.Error as exc:
        raise _process_action_error(exc) from exc


def _validate_plan(plan):
    if not isinstance(plan, ApplicationPlan) or not isinstance(plan.targets, tuple) or not plan.targets:
        raise ProcessActionError("The application plan is invalid. Select the application again.")
    if not isinstance(plan.selected, ProcessTarget) or not isinstance(plan.root, ProcessTarget):
        raise ProcessActionError("The application plan is invalid. Select the application again.")
    identities = set()
    for target in plan.targets:
        if not isinstance(target, ProcessTarget):
            raise ProcessActionError("The application plan is invalid. Select the application again.")
        _validate_identity(target.pid, target.created)
        if target.pid in identities:
            raise ProcessActionError("The application plan contains duplicate processes. Select it again.")
        identities.add(target.pid)
    for target in (plan.root, plan.selected):
        _validate_identity(target.pid, target.created)
        if not any(item.pid == target.pid and item.created == target.created for item in plan.targets):
            raise ProcessActionError("The application plan is incomplete. Select the application again.")
    if plan.root.pid != plan.selected.pid and not _same_executable(plan.root.exe, plan.selected.exe):
        raise ProcessActionError("The application's executable could not be verified. Select it again.")


def end_application(plan, *, _critical=None, _terminate=None):
    """End the confirmed root first, then its captured children, and verify exit once."""
    _validate_plan(plan)
    try:
        root_process, root_name = _current_process(plan.root.pid, plan.root.created, _critical=_critical)
    except psutil.Error as exc:
        raise _process_action_error(exc) from exc
    verified = {plan.root.pid: root_process}
    exited, changed, denied, blocked = [], [], [], []
    # Verify all captured identities/protections before making the first change.
    for target in plan.targets:
        if target.pid == plan.root.pid:
            continue
        try:
            process, _ = _current_process(target.pid, target.created, _critical=_critical)
            verified[target.pid] = process
        except psutil.NoSuchProcess:
            exited.append(target.pid)
        except _StaleProcessError:
            changed.append(target.pid)
        except psutil.AccessDenied:
            denied.append(target.pid)
        except ProcessActionError:
            blocked.append(target.pid)
        except psutil.Error as exc:
            raise _process_action_error(exc) from exc
    ordered = (plan.root,) + tuple(target for target in plan.targets if target.pid != plan.root.pid)
    requested = []
    for target in ordered:
        if target.pid not in verified:
            continue
        try:
            _current_process(target.pid, target.created, _critical=_critical)
            process = verified[target.pid]
            (_terminate or _terminate_verified)(process, target.created)
            requested.append(process)
        except psutil.NoSuchProcess:
            exited.append(target.pid)
        except _StaleProcessError:
            if target.pid == plan.root.pid:
                raise
            changed.append(target.pid)
        except psutil.AccessDenied as exc:
            if target.pid == plan.root.pid:
                raise _process_action_error(exc) from exc
            denied.append(target.pid)
        except ProcessActionError:
            if target.pid == plan.root.pid:
                raise
            blocked.append(target.pid)
        except psutil.Error as exc:
            if target.pid == plan.root.pid:
                raise _process_action_error(exc) from exc
            denied.append(target.pid)
    pending = []
    verification_failed = False
    if requested:
        try:
            gone, pending = psutil.wait_procs(requested, timeout=2.0)
            exited.extend(process.pid for process in gone)
        except psutil.Error:
            verification_failed = True
            pending = requested
    parts = [f"{root_name}: {len(set(exited))} process(es) confirmed exited."]
    if pending:
        parts.append(f"Termination requested for {len(pending)} process(es); " +
                     ("Windows could not confirm exit." if verification_failed else "still running after 2 seconds."))
    if denied:
        parts.append("Permission/error prevented ending PID(s): " + ", ".join(map(str, denied)) + ".")
    if blocked:
        parts.append("Protected/unverified PID(s) skipped: " + ", ".join(map(str, blocked)) + ".")
    if changed:
        parts.append("Reused PID(s) skipped: " + ", ".join(map(str, changed)) + ".")
    return " ".join(parts)


def _priority(handle):
    value = _kernel().GetPriorityClass(handle)
    if not value:
        raise ProcessActionError("Windows could not read this priority class.")
    return value


def get_process_priority(pid, created):
    with _verified_handle(pid, created) as handle:
        return _priority(handle)


def set_process_priority(pid, created, priority_class):
    """The UI confirms High explicitly. Realtime is never a valid request."""
    if isinstance(priority_class, str):
        priority_class = PRIORITY_CLASSES.get(priority_class)
    if not isinstance(priority_class, int) or priority_class not in PRIORITY_CLASSES.values():
        raise ProcessActionError("Unsupported priority class.")
    label = next(name for name, value in PRIORITY_CLASSES.items() if value == priority_class)
    with _verified_handle(pid, created, _SET) as handle:
        _verify_time(handle, created)
        if not _kernel().SetPriorityClass(handle, priority_class):
            raise ProcessActionError("Windows denied the priority change.")
        if _priority(handle) != priority_class:
            raise ProcessActionError("Windows did not confirm the requested priority class.")
    return f"PID {pid} priority is now {label}."


def _read_eco(handle):
    get_info = getattr(_kernel(), "GetProcessInformation", None)
    state = PROCESS_POWER_THROTTLING_STATE(1, 0, 0)
    if get_info is None or not get_info(handle, _POWER_THROTTLING, ctypes.byref(state), ctypes.sizeof(state)):
        raise ProcessActionError("EcoQoS is unavailable for this process or Windows version.")
    return state


def _eco_label(state):
    if not state.ControlMask & _EXECUTION_SPEED:
        return "System managed"
    return "Enabled" if state.StateMask & _EXECUTION_SPEED else "Disabled"


def get_process_eco_qos(pid, created):
    with _verified_handle(pid, created) as handle:
        return _eco_label(_read_eco(handle))


def process_policy(pid, created):
    """Read both properties with one limited query handle for cached enrichment."""
    try:
        with _verified_handle(pid, created) as handle:
            try:
                priority = _priority(handle)
            except ProcessActionError:
                priority = None
            try:
                eco = _eco_label(_read_eco(handle))
            except ProcessActionError:
                eco = None
            return priority, eco
    except ProcessActionError:
        return None, None


# Keep only prior execution-speed bits. Other policy bits can change independently
# between toggles and must always come from the most recent Windows reading.
_eco_history = OrderedDict()
_eco_lock = threading.Lock()


def set_process_eco_qos(pid, created, enabled):
    if not isinstance(enabled, bool):
        raise ProcessActionError("Choose whether to enable EcoQoS.")
    with _eco_lock, _verified_handle(pid, created, _SET) as handle:
        set_info = getattr(_kernel(), "SetProcessInformation", None)
        if set_info is None:
            raise ProcessActionError("This Windows version cannot set EcoQoS.")
        current = _read_eco(handle)
        key = (pid, _verify_time(handle, created))
        before = (current.ControlMask & _EXECUTION_SPEED, current.StateMask & _EXECUTION_SPEED)
        requested = (_EXECUTION_SPEED, _EXECUTION_SPEED if enabled else 0)
        if before == requested:
            return f"PID {pid} EcoQoS is already {_eco_label(current).lower()}."
        history = _eco_history.get(key)
        undo = history is not None and history[1] == before
        control, state = history[0] if undo else requested
        desired = PROCESS_POWER_THROTTLING_STATE(
            1, (current.ControlMask & ~_EXECUTION_SPEED) | control,
            (current.StateMask & ~_EXECUTION_SPEED) | state)
        _verify_time(handle, created)
        if not set_info(handle, _POWER_THROTTLING, ctypes.byref(desired), ctypes.sizeof(desired)):
            raise ProcessActionError("Windows refused the EcoQoS policy change.")
        after = _read_eco(handle)
        if (after.ControlMask, after.StateMask) != (desired.ControlMask, desired.StateMask):
            raise ProcessActionError("Windows did not confirm the requested EcoQoS policy.")
        _eco_history.pop(key, None)
        if not undo:
            _eco_history[key] = (before, requested)
            if len(_eco_history) > 256:
                _eco_history.popitem(last=False)
    return f"PID {pid} EcoQoS is now {_eco_label(after).lower()}."


def action_availability(pid, created):
    """Probe access for a captured menu target. Every action rechecks at use."""
    result = {"priority": False, "eco": False, "eco_state": None, "end": False, "reason": ""}
    try:
        with _verified_handle(pid, created, _TERMINATE):
            result["end"] = True
    except ProcessActionError as exc:
        result["reason"] = str(exc)
    try:
        with _verified_handle(pid, created, _SET) as handle:
            result["priority"] = True
            if getattr(_kernel(), "SetProcessInformation", None) is not None:
                result["eco_state"] = _eco_label(_read_eco(handle))
                result["eco"] = True
            else:
                result["reason"] = "EcoQoS is unsupported on this Windows version."
    except ProcessActionError as exc:
        result["reason"] = str(exc)
    return result


def _process_value(pid, created, reader, field):
    try:
        process, _ = _current_process(pid, created, protect=False)
        value = reader(process)
        _current_process(pid, created, protect=False)
    except (psutil.Error, OSError) as exc:
        raise _process_action_error(exc) from exc
    if not value:
        raise ProcessActionError(f"The process {field} is unavailable.")
    return value


def get_process_command_line(pid, created):
    """Reconstruct Windows quoting from the full argument list, only on request."""
    args = _process_value(pid, created, lambda process: process.cmdline(), "command line")
    return subprocess.list2cmdline(args)


def get_process_executable(pid, created):
    return _process_value(pid, created, lambda process: process.exe(), "executable path")


def open_file_location(exe_path):
    """Ask Windows Explorer to select a local file. Never execute the target."""
    # Validate before isfile(). UNC/device paths, ADS, reserved names and mapped
    # network drives must not trigger a filesystem probe.
    if (not isinstance(exe_path, str) or not re.fullmatch(r"[a-zA-Z]:\\[^/:]+", exe_path)
            or ntpath.isreserved(exe_path) or ntpath.normpath(exe_path) != exe_path
            or _kernel().GetDriveTypeW(exe_path[:3]) not in (2, 3, 5, 6)
            or not os.path.isfile(exe_path)):
        raise ProcessActionError("The executable path is unavailable.")
    folder = ctypes.create_unicode_buffer(32768)
    if not 0 < _kernel().GetWindowsDirectoryW(folder, len(folder)) < len(folder):
        raise ProcessActionError("Could not locate Windows Explorer.")
    try:
        subprocess.Popen([ntpath.join(folder.value, "explorer.exe"), "/select,", exe_path])
    except OSError as exc:
        raise ProcessActionError("Windows Explorer could not open this location.") from exc
    return "Opened file location."


def _optional(reader, *args, **kwargs):
    """An inaccessible field must not suppress the rest of a verified details view."""
    try:
        return reader(*args, **kwargs)
    except (psutil.Error, ProcessActionError, OSError, NotImplementedError, AttributeError):
        return None


def _private_ws(pid, created):
    """GPU rows don't include private WS. Older Windows may only populate EX."""
    from cpuwatch_processes import MemoryCountersEx2
    counters = MemoryCountersEx2()
    counters.cb = ctypes.sizeof(counters)
    counters.private_ws = ctypes.c_size_t(-1).value
    with _verified_handle(pid, created) as handle:
        if (_kernel().K32GetProcessMemoryInfo(handle, ctypes.byref(counters), ctypes.sizeof(counters))
                and counters.cb == ctypes.sizeof(counters)
                and counters.private_ws <= counters.ws):
            return counters.private_ws


def _affinity_mask(pid, created):
    mask, system = ctypes.c_size_t(), ctypes.c_size_t()
    with _verified_handle(pid, created) as handle:
        if _kernel().GetProcessAffinityMask(handle, ctypes.byref(mask), ctypes.byref(system)) and mask.value:
            return f"0x{mask.value:X}"


def _cpu_sample(pid, created):
    """Measure a GPU-only row's current CPU rates on the details worker."""
    logical = psutil.cpu_count(logical=True)
    if not logical:
        return None
    with _verified_handle(pid, created) as handle:
        stamp, k0, u0 = _verified_times(handle, created)
        start = time.perf_counter_ns()
        time.sleep(0.125)
        _, k1, u1 = _verified_times(handle, stamp)
        elapsed = time.perf_counter_ns() - start
    if elapsed <= 0 or k1 < k0 or u1 < u0:
        return None
    # FILETIME units are 100 ns. Normalized CPU uses all LPs on the machine.
    raw = ((u1 - u0) + (k1 - k0)) * 10_000 / elapsed
    return raw / logical, raw, (k1 - k0) * 10_000 / (elapsed * logical)


def _address(address):
    if not address:
        return "-"
    host, port = address[:2]
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _endpoints(process):
    groups = {"TCP listeners": [], "TCP established": [], "UDP bindings": []}
    connections = _optional(lambda: process.net_connections(kind="inet"))
    if connections is None:
        return dict.fromkeys(groups, "-")
    for connection in connections:
        local = _address(connection.laddr)
        if connection.type == socket.SOCK_DGRAM:
            groups["UDP bindings"].append(local)
        elif connection.type == socket.SOCK_STREAM:
            if connection.status == psutil.CONN_LISTEN:
                groups["TCP listeners"].append(local)
            elif connection.status == psutil.CONN_ESTABLISHED:
                groups["TCP established"].append(f"{local} -> {_address(connection.raddr)}")
    return {label: "\n".join(sorted(values)) or "None" for label, values in groups.items()}


def _parent_chain(process):
    names = []
    seen = {process.pid}
    while len(names) < 64:
        parent = _optional(process.parent)
        if parent is None or parent.pid in seen:
            break
        if parent.create_time() > process.create_time():
            break
        seen.add(parent.pid)
        names.append(f"{_optional(parent.name) or '?'} (PID {parent.pid})")
        process = parent
    return "\n".join(names)


def _family(process, created):
    plan = _optional(capture_application, process.pid, created)
    targets = (f"{target.name} (PID {target.pid})" for target in plan.targets) if plan else ()
    return {"Parent chain": _optional(_parent_chain, process),
            "Application root": f"{plan.root.name} (PID {plan.root.pid})" if plan else None,
            "Captured family": "\n".join(targets)}


def _libraries(pid, created, name, entry):
    from cpuwatch_processes import process_modules
    stamp = created if isinstance(created, int) and created > _EPOCH else None
    modules = _optional(process_modules, pid, _unix(created), stamp) or ()
    labels = runtime_labels(name, modules, entry.get("services"))
    relevant = sorted(module for module in modules if runtime_labels("", (module,)))
    return {"Runtime": ", ".join(dict.fromkeys((*labels, *(entry.get("stack") or ())))),
            "Runtime and GPU libraries": "\n".join(relevant) or ("None identified" if modules else None)}


def _gpu_counters(row):
    def memory(key):
        if (key == "local" and row.get("bogus")) or (key == "ded" and row.get("ded_bad")):
            return "Invalid counter"
        value = row.get(key)
        # NVML can report the all-ones sentinel instead of a WDDM allocation.
        if value is not None and 0 <= value < 2**63:
            return hb(value)
        return "-"

    counters = {"Busiest engine": pct(row.get("gpu"), 1), "Resident VRAM": memory("local"),
                "Dedicated": memory("ded"), "Shared": memory("sh"), "GPU commit": memory("commit"),
                "Non-local": memory("nonlocal"), "NVML memory": memory("nvml_mem")}
    for key, label in (("cuda", "Compute context"), ("gfx", "Graphics context")):
        if row.get(key):
            counters[label] = "Detected"
    for engine, value in (row.get("eng") or {}).items():
        counters[f"Engine {engine}"] = pct(value, 1)
    for key, label in (("sm", "SM"), ("mem", "Memory"), ("enc", "Encoder"), ("dec", "Decoder")):
        value = (row.get("pu") or {}).get(key)
        if value is not None and 0 <= value <= 100:
            counters[f"NVML {label}"] = pct(value, 1)
    return counters


def _collect_details(process, name, created, row):
    pid = process.pid
    entry = row.get("e") or {}
    gpu = "eng" in row or "local" in row or "gpu" in row
    command = _optional(process.cmdline)
    cpu = row.get("cpu", entry.get("cpu"))
    raw, kernel = row.get("core_cpu"), row.get("kernel")
    if gpu:
        measured = _optional(_cpu_sample, pid, created)
        if measured is not None:
            cpu, raw, kernel = measured
    times = _optional(process.cpu_times)
    kernel_seconds = getattr(times, "system", None)
    affinity = _optional(lambda: process.cpu_affinity())
    mem = _optional(process.memory_info)
    private = row.get("mem")
    if private is None:
        private = _optional(_private_ws, pid, created)
    commit = getattr(mem, "private", None) if gpu else row.get("commit", getattr(mem, "private", None))
    io = _optional(process.io_counters)
    priority, eco = process_policy(pid, created)
    label = next((name for name, value in PRIORITY_CLASSES.items() if value == priority), None)
    sections = {
        "Identity": {"Process": name, "PID": pid, "Executable": _optional(process.exe),
                     "Account": _optional(process.username),
                     "Created": datetime.datetime.fromtimestamp(_unix(created)).astimezone().isoformat(" ")},
        "Command": {"Command line": subprocess.list2cmdline(command) if command else None,
                    "Working directory": _optional(process.cwd)},
        "CPU": {"Machine CPU": pct(cpu, 2), "Core equivalent": pct(raw, 2),
                "Kernel CPU": pct(kernel, 2),
                "Kernel time": f"{kernel_seconds:,.3f} s" if kernel_seconds is not None else None,
                "Affinity": ", ".join(map(str, affinity)) if affinity else None,
                "Affinity mask": _optional(_affinity_mask, pid, created)},
        "Memory": {"Private working set": hb(private), "Total working set": hb(row.get("ws", getattr(mem, "rss", None))),
                   "Private commit": hb(commit)},
        "Activity": {"Threads": row.get("threads") if row.get("threads") is not None else _optional(process.num_threads),
                     "Handles": row.get("handles") if row.get("handles") is not None else _optional(lambda: process.num_handles()),
                     "Page faults": row.get("faults", getattr(mem, "num_page_faults", None))},
        "Scheduling": {"Priority class": label, "Base priority": row.get("base_priority"), "EcoQoS": eco},
        "Application": _family(process, created),
        "Network": _endpoints(process),
        "Libraries": _libraries(pid, created, name, entry),
    }
    for key in ("read", "write", "other"):
        field = f"{key}_bytes"
        sections["Activity"][f"{key.title()} total"] = hb(row.get(field, getattr(io, field, None)))
        sections["Activity"][f"{key.title()} operations"] = getattr(io, f"{key}_count", None)
    if gpu:
        sections["GPU"] = _gpu_counters(row)
    return {section: {key: str(value) if value is not None and value != "" else "-"
                      for key, value in fields.items()} for section, fields in sections.items()}


def inspect_process_details(pid, created, row_snapshot):
    """Return detached text. Never publish mixed data if the process exits or changes."""
    _validate_identity(pid, created, protect=False)
    row = row_snapshot or {}
    entry = row.get("e") or {}
    if row.get("pid", pid) != pid or entry.get("pid", pid) != pid:
        raise _StaleProcessError(_STALE)
    if row.get("filetime") is not None:
        if not matches_filetime(row["filetime"], created):
            raise _StaleProcessError(_STALE)
        created = row["filetime"]
    for value in (row.get("created"), entry.get("created")):
        if value is not None and value != _unix(created):
            raise _StaleProcessError(_STALE)
    try:
        process, name = _current_process(pid, created, protect=False)
        details = _collect_details(process, name, created, row)
        _current_process(pid, created, protect=False)
        return details
    except (psutil.Error, OSError) as exc:
        raise _process_action_error(exc) from exc
