"""Session-owned Windows CPU and system telemetry. Importing this module opens no DLLs.

The parsers and aggregation routines work with detached values so that their
edge cases can be exercised on any host. Rates in the public snapshot are per
second, sizes are bytes, link speed is bits/s and percentages are unscaled.
"""

import ctypes as ct
import json
import math
import os
import re
import struct
import subprocess
import threading
import time
import uuid


U8, U16, U32, U64 = ct.c_uint8, ct.c_uint16, ct.c_uint32, ct.c_uint64
PTR, SIZE, WSTR = ct.c_void_p, ct.c_size_t, ct.c_wchar_p
OUT32 = ct.POINTER(U32)
MIB = 1024 ** 2


def _library(name):
    if os.name != "nt":
        raise OSError("Windows APIs unavailable")
    return ct.WinDLL(name, use_last_error=True, winmode=0x800)  # LOAD_LIBRARY_SEARCH_SYSTEM32


def _bind(lib, name, result, *args):
    func = getattr(lib, name)
    func.restype, func.argtypes = result, args
    return func


def _check(ok):
    if not ok:
        raise ct.WinError(ct.get_last_error())


def _query_buffer(read):
    """Win32 size-in-bytes APIs. Recheck the returned length after growth."""
    capacity = 0
    for _ in range(5):
        buf = ct.create_string_buffer(capacity) if capacity else None
        length = U32(capacity)
        if read(buf, capacity, ct.byref(length)):
            if length.value > capacity:
                raise ValueError("truncated system information")
            return buf.raw[:length.value] if buf else b""
        if ct.get_last_error() != 122:  # ERROR_INSUFFICIENT_BUFFER
            raise ct.WinError(ct.get_last_error())
        capacity = max(capacity * 2, length.value)
        if capacity > 16 * MIB:
            break
    raise ValueError("unstable system information size")


def _records(data, size_first=False):
    start = 0
    while start < len(data):
        if len(data) - start < 8:
            raise ValueError("truncated record header")
        kind, size = struct.unpack_from("<II", data, start)
        if size_first:
            size, kind = kind, size
        if size < 8 or size > len(data) - start:
            raise ValueError("invalid record length")
        yield kind, data[start:start + size]
        start += size


def _members(masks):
    return tuple((g, i) for g, mask in masks for i in range(mask.bit_length()) if mask & (1 << i))


def parse_topology(data, width=ct.sizeof(PTR)):
    """Decode SYSTEM_LOGICAL_PROCESSOR_INFORMATION_EX, including old single-mask records."""
    if width not in (4, 8):
        raise ValueError("invalid affinity width")
    affinity = struct.Struct("<QH6x" if width == 8 else "<IH6x")
    result = {k: [] for k in ("cores", "sockets", "dies", "numa", "groups", "caches")}
    for kind, row in _records(data):
        if kind not in range(7):
            continue
        if len(row) < 32:
            raise ValueError("short topology record")
        if kind == 4:  # RelationGroup
            count = struct.unpack_from("<H", row, 10)[0]
            if 32 + (40 + width) * count > len(row):
                raise ValueError("short group record")
            for group in range(count):
                pos = 32 + group * (40 + width)
                mask = int.from_bytes(row[pos + 40:pos + 40 + width], "little")
                if mask.bit_count() != row[pos + 1]:
                    raise ValueError("inconsistent group mask")
                result["groups"].append(dict(group=group, maximum=row[pos], active=row[pos+1], mask=mask))
            continue
        pos = 40 if kind == 2 else 32
        if len(row) < pos:
            raise ValueError("short cache record")
        count = struct.unpack_from("<H", row, pos - 2)[0]
        if kind in (1, 2):  # Older SDKs reserved the count field.
            count = count or 1
        if not count or pos + count * affinity.size > len(row):
            raise ValueError("invalid affinity count")
        masks = []
        for n in range(count):
            mask, group = affinity.unpack_from(row, pos + n * affinity.size)
            masks.append((group, mask))
        item = dict(masks=tuple(masks))
        if kind == 2:
            level, assoc, line, size, typ = struct.unpack_from("<BBHII", row, 8)
            item.update(level=level, associativity=assoc, line_size=line, size=size, type=typ)
            result["caches"].append(item)
        elif kind in (1, 6):
            item["node"] = struct.unpack_from("<I", row, 8)[0]
            result["numa"].append(item)
        else:
            item.update(flags=row[8], smt=bool(row[8] & 1), efficiency=row[9])
            result[{0: "cores", 3: "sockets", 5: "dies"}[kind]].append(item)
    return result


def parse_cpu_sets(data):
    fields = ("id", "group", "index", "core", "llc", "numa", "efficiency", "flags")
    result = {}
    for kind, row in _records(data, size_first=True):
        if kind:
            continue
        if len(row) < 20:
            raise ValueError("short CPU-set record")
        item = dict(zip(fields, struct.unpack_from("<IH6B", row, 8)))
        item["parked"] = bool(item["flags"] & 1)
        key = (item["group"], item["index"])
        if key in result:
            raise ValueError("duplicate CPU-set processor")
        result[key] = item
    return result


def topology_summary(topology, brand, logical=None, groups=None):
    cores = topology["cores"]
    members = [key for c in cores for key in _members(c["masks"])]
    active = _members((g["group"], g["mask"]) for g in topology["groups"])
    keys = sorted(set(active or members))
    logical = logical or len(keys) or None
    valid = len(members) == logical and sorted(members) == keys
    classes = sorted({c["efficiency"] for c in cores})
    hybrid = valid and len(classes) == 2 and "intel" in (brand or "").lower()
    p = sum(c["efficiency"] == classes[-1] for c in cores) if hybrid else None
    labels = {}
    l3 = [c for c in topology["caches"] if c["level"] == 3]
    domains = sorted({tuple(sorted(_members(c["masks"]))) for c in l3})
    if hybrid:
        for core in cores:
            label = "P" if core["efficiency"] == classes[-1] else "E"
            labels.update(dict.fromkeys(_members(core["masks"]), label))
    elif sorted(key for domain in domains for key in domain) == keys:
        for i, domain in enumerate(domains):
            labels.update(dict.fromkeys(domain, f"L3-{i}"))
    return dict(cores=len(cores) if valid else None, logical=logical,
                groups=groups or len(topology["groups"]) or None,
                sockets=len(topology["sockets"]) or None,
                numa=len({n["node"] for n in topology["numa"]}) or None,
                l3_bytes=sum(c["size"] for c in l3) or None,
                l3_domains=len(domains) or None, p_cores=p,
                e_cores=len(cores)-p if hybrid else None,
                labels={k: labels.get(k, f"G{k[0]}") for k in keys})


def processor_instances(names, topology, keys):
    """Validate PDH node,ordinal names against known processors before labeling cells."""
    names = {n for n in names if re.fullmatch(r"[0-9]+,[0-9]+", n)}
    by_group = {f"{g},{i}": (g, i) for g, i in keys}
    nodes = {}
    for row in topology["numa"]:
        nodes.setdefault(row["node"], set()).update(_members(row["masks"]))
    by_node = {f"{n},{i}": key for n, members in nodes.items()
               for i, key in enumerate(sorted(members))}
    matches = [candidate for candidate in (by_group, by_node)
               if candidate.keys() == names and sorted(candidate.values()) == sorted(keys)]
    if not matches or matches[0] != matches[-1]:
        return {}
    return {key: name for name, key in matches[0].items()}


def _checked_labels(labels, sets, result, errors):
    if not sets:
        return labels
    if set(sets) != set(labels):
        errors.append("CPU-set membership differs from topology, using processor groups")
        result.update(cores=None, p_cores=None, e_cores=None)
        return {k: f"G{k[0]}" for k in sorted(sets)}
    if result["p_cores"]:
        classes = {sets[key]["efficiency"] for key in labels}
        if len(classes) <= 1:
            return labels
        fastest = max(classes)
        if len(classes) != 2 or any((sets[key]["efficiency"] == fastest) != (label == "P")
                                    for key, label in labels.items()):
            errors.append("Conflicting processor efficiency classes, using processor groups")
            result.update(p_cores=None, e_cores=None)
            return {k: f"G{k[0]}" for k in labels}
    return labels


class MEMORYSTATUSEX(ct.Structure):
    _fields_ = [("dwLength", U32), ("dwMemoryLoad", U32)] + [
        ("ull" + name, U64) for name in ("TotalPhys", "AvailPhys", "TotalPageFile", "AvailPageFile",
                                        "TotalVirtual", "AvailVirtual", "AvailExtendedVirtual")]


class PERFORMANCE_INFORMATION(ct.Structure):
    _fields_ = [("cb", U32)] + [(name, SIZE) for name in (
        "CommitTotal", "CommitLimit", "CommitPeak", "PhysicalTotal", "PhysicalAvailable",
        "SystemCache", "KernelTotal", "KernelPaged", "KernelNonpaged", "PageSize")
    ] + [("HandleCount", U32), ("ProcessCount", U32), ("ThreadCount", U32)]


class ENUM_PAGE_FILE_INFORMATION(ct.Structure):
    _fields_ = [("cb", U32), ("Reserved", U32), ("TotalSize", SIZE), ("TotalInUse", SIZE), ("PeakUsage", SIZE)]


class PROCESSOR_POWER_INFORMATION(ct.Structure):
    _fields_ = [(s, U32) for s in ("Number", "MaxMhz", "CurrentMhz", "MhzLimit", "MaxIdleState", "CurrentIdleState")]


def _fields(item):
    return {name: getattr(item, name) for name, _ in item._fields_}


def _pagefiles(psapi, page_size):
    callback = ct.WINFUNCTYPE(U32, PTR, ct.POINTER(ENUM_PAGE_FILE_INFORMATION), WSTR)
    rows = []

    @callback
    def capture(context, ptr, name):
        item = ptr.contents
        rows.append(dict(name=name, capacity=item.TotalSize * page_size,
                         used=item.TotalInUse * page_size, peak=item.PeakUsage * page_size))
        return 1

    _check(_bind(psapi, "EnumPageFilesW", U32, callback, PTR)(capture, None))
    return rows


def _identity():
    import winreg
    path = r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path) as key:
        brand = winreg.QueryValueEx(key, "ProcessorNameString")[0].strip()
        try:
            base = winreg.QueryValueEx(key, "~MHz")[0]
        except OSError:
            base = None
        # This is the boot-time registry reading for processor 0. It must not
        # be used as a measured clock or as the nominal speed of every core.
        return brand, base if isinstance(base, int) and base > 0 else None


def _host(kernel):
    buf = ct.create_unicode_buffer(256)
    _check(_bind(kernel, "GetComputerNameW", U32, WSTR, OUT32)(buf, ct.byref(U32(len(buf)))))
    return buf.value


def _power_plan(kernel, power):
    free = _bind(kernel, "LocalFree", PTR, PTR)
    active = _bind(power, "PowerGetActiveScheme", U32, PTR, ct.POINTER(PTR))
    friendly = _bind(power, "PowerReadFriendlyName", U32, PTR, PTR, PTR, PTR, PTR, OUT32)
    guid = PTR()
    code = active(None, ct.byref(guid))
    if code or not guid:
        raise ct.WinError(code)
    try:
        key = str(uuid.UUID(bytes_le=ct.string_at(guid, 16)))
        size = U32()
        code = friendly(None, guid, None, None, None, ct.byref(size))
        if code in (0, 234) and 0 < size.value <= 65536:
            buf = ct.create_unicode_buffer((size.value+1)//2)
            if not friendly(None, guid, None, None, buf, ct.byref(size)):
                return key, buf.value
        return key, None
    finally:
        free(guid)


def _power_info(power, count):
    rows = (PROCESSOR_POWER_INFORMATION * count)()
    call = _bind(power, "CallNtPowerInformation", U32, U32, PTR, U32, PTR, U32)
    status = call(11, None, 0, rows, ct.sizeof(rows))
    if status:
        raise OSError(f"ProcessorInformation 0x{status:08x}")
    return [_fields(r) for r in rows]


class _Service(ct.Structure):
    _fields_ = [("name", WSTR), ("display", WSTR), ("service_type", U32),
                ("state", U32), ("status", U32 * 5), ("pid", U32), ("flags", U32)]


def service_pid_map():
    """Return a detached service membership map for the enrichment cache."""
    scm = _library("advapi32")
    open_manager = _bind(scm, "OpenSCManagerW", PTR, WSTR, WSTR, U32)
    close = _bind(scm, "CloseServiceHandle", U32, PTR)
    enum = _bind(scm, "EnumServicesStatusExW", U32, PTR, U32, U32, U32,
                 PTR, U32, OUT32, OUT32, OUT32, WSTR)
    manager = open_manager(None, None, 4)  # SC_MANAGER_ENUMERATE_SERVICE
    _check(manager)
    try:
        rows = {}
        resume = U32()
        buf = ct.create_string_buffer(256 * 1024)
        for _ in range(64):
            count, needed = U32(), U32()
            ok = enum(manager, 0, 0x30, 1, buf, len(buf), ct.byref(needed),
                      ct.byref(count), ct.byref(resume), None)
            code = 0 if ok else ct.get_last_error()
            if code not in (0, 234) or (code and not count.value):
                raise ct.WinError(code)
            for s in (_Service * count.value).from_buffer(buf):
                # dwProcessId is undefined during start/stop pending states.
                if s.pid and s.state in (4, 5, 6, 7) and s.name:
                    rows.setdefault(s.pid, set()).add(s.name)
            if ok:
                return {pid: tuple(sorted(names, key=str.casefold)) for pid, names in rows.items()}
        raise OSError("unstable service table")
    finally:
        close(manager)


class MIB_IF_ROW2(ct.Structure):
    _fields_ = [
        ("InterfaceLuid", U64), ("InterfaceIndex", U32), ("InterfaceGuid", U8 * 16),
        ("Alias", U16 * 257), ("Description", U16 * 257), ("PhysicalAddressLength", U32),
        ("PhysicalAddress", U8 * 32), ("PermanentPhysicalAddress", U8 * 32),
        ("Mtu", U32), ("Type", U32), ("TunnelType", U32), ("MediaType", U32),
        ("PhysicalMediumType", U32), ("AccessType", U32), ("DirectionType", U32),
        ("InterfaceAndOperStatusFlags", U8), ("OperStatus", U32), ("AdminStatus", U32),
        ("MediaConnectState", U32), ("NetworkGuid", U8 * 16), ("ConnectionType", U32),
    ] + [(k, U64) for k in (
        "TransmitLinkSpeed", "ReceiveLinkSpeed", "InOctets", "InUcastPkts", "InNUcastPkts",
        "InDiscards", "InErrors", "InUnknownProtos", "InUcastOctets", "InMulticastOctets",
        "InBroadcastOctets", "OutOctets", "OutUcastPkts", "OutNUcastPkts", "OutDiscards",
        "OutErrors", "OutUcastOctets", "OutMulticastOctets", "OutBroadcastOctets", "OutQLen")]


class MIB_IF_TABLE2(ct.Structure):
    _fields_ = [("count", U32), ("table", MIB_IF_ROW2 * 1)]


def _adapters(lib, raw=False):
    ptr = ct.POINTER(MIB_IF_TABLE2)()
    free = _bind(lib, "FreeMibTable", None, PTR)
    code = _bind(lib, "GetIfTable2", U32, ct.POINTER(type(ptr)))(ct.byref(ptr))
    if code or not ptr:
        raise ct.WinError(code)
    try:
        table = ptr.contents
        if table.count > 65536:
            raise ValueError("invalid interface count")
        records = (MIB_IF_ROW2 * table.count).from_address(ct.addressof(table) + MIB_IF_TABLE2.table.offset)
        result = []
        for r in records:
            if raw:
                item = {k: getattr(r, k) for k, typ in r._fields_ if typ in (U8, U32, U64)}
                item["Alias"] = bytes(r.Alias).decode("utf-16le", "replace").split("\0", 1)[0]
            else:
                item = dict(InterfaceLuid=r.InterfaceLuid, OperStatus=r.OperStatus, Type=r.Type,
                            InterfaceAndOperStatusFlags=r.InterfaceAndOperStatusFlags,
                            InOctets=r.InOctets, OutOctets=r.OutOctets, ReceiveLinkSpeed=r.ReceiveLinkSpeed)
            item["InterfaceGuid"] = str(uuid.UUID(bytes_le=bytes(r.InterfaceGuid)))
            item["Description"] = bytes(r.Description).decode("utf-16le", "replace").split("\0", 1)[0]
            result.append(item)
        return result
    finally:
        free(ptr)


def _psutil_adapters():
    """A degraded path without native hardware flags. Keep MACs out of raw output."""
    import psutil
    stats, addresses = psutil.net_if_stats(), psutil.net_if_addrs()
    rows = []
    for alias, io in psutil.net_io_counters(pernic=True, nowrap=False).items():
        stat = stats.get(alias)
        mac = next((a.address for a in addresses.get(alias, ()) if a.family == psutil.AF_LINK), None)
        rows.append(dict(Alias=alias, source="psutil", up=stat.isup if stat else None, _mac=mac,
                         ReceiveLinkSpeed=stat.speed * 1_000_000 if stat and stat.speed > 0 else None,
                         InOctets=io.bytes_recv, OutOctets=io.bytes_sent, InErrors=io.errin, OutErrors=io.errout,
                         InDiscards=io.dropin, OutDiscards=io.dropout))
    return rows


def physical(row):
    if row.get("source") == "psutil":
        # psutil lacks the hardware flag. Only use common physical interface
        # names, and disclose that this selection is an approximation.
        return bool(row["up"] and row["_mac"] and re.fullmatch(
            r"(?:ethernet|wi-?fi|wlan|lan|eth|en[a-z]*)\s*\d*", row["Alias"], re.I))
    flags = row["InterfaceAndOperStatusFlags"]
    return (row["OperStatus"] == 1 and row["Type"] not in (23, 24, 131)
            and flags & 1 and not flags & 0x92  # hardware, no filter/disconnected/endpoint
            and not re.search(r"\b(?:hyper-v|virtual|vpn|tunnel|loopback)\b", row["Description"], re.I))


class NetworkRates:
    def __init__(self):
        self.previous = {}
        self.then = None

    def sample(self, rows, now):
        current = {r.get("InterfaceLuid", r.get("Alias")): r for r in rows if physical(r)}
        elapsed = now - self.then if self.then is not None else 0

        def rate(key):
            if elapsed <= 0 or not current or current.keys() != self.previous.keys():
                return None
            total = 0
            for luid, row in current.items():
                prev = self.previous[luid]
                if (row.get("InterfaceGuid") != prev.get("InterfaceGuid")
                        or row.get("_mac") != prev.get("_mac") or row[key] < prev[key]):
                    return None
                total += row[key] - prev[key]
            return total / elapsed

        speeds = [r["ReceiveLinkSpeed"] for r in current.values()
                  if 0 < (r["ReceiveLinkSpeed"] or 0) < 2**64-1]
        result = dict(rx_bps=rate("InOctets"), tx_bps=rate("OutOctets"), link_bps=max(speeds, default=None))
        self.previous, self.then = current, now
        return result


# Counter keys also drive the provenance view. Scalars use the empty instance name.
_OBJECTS = {
    "Processor Information(*)": {
        "utility": "% Processor Utility", "busy": "% Processor Time",
        "user": "% User Time", "kernel": "% Privileged Time",
        "dpc": "% DPC Time", "isr": "% Interrupt Time",
        "performance": "% Processor Performance", "actual_mhz": "Actual Frequency",
        "requested_mhz": "Processor Frequency", "parking": "Parking Status",
        "c1": "% C1 Time", "c2": "% C2 Time", "c3": "% C3 Time",
        "irq_s": "Interrupts/sec", "dpc_s": "DPCs Queued/sec",
    },
    "Thermal Zone Information(*)": {"thermal_tenths": "High Precision Temperature",
                                    "thermal": "Temperature"},
    "System": {"context_s": "Context Switches/sec", "calls_s": "System Calls/sec",
               "queue": "Processor Queue Length", "uptime": "System Up Time"},
    "Memory": {
        "available": "Available Bytes", "free": "Free & Zero Page List Bytes",
        "modified": "Modified Page List Bytes", "reserve": "Standby Cache Reserve Bytes",
        "normal": "Standby Cache Normal Priority Bytes", "core": "Standby Cache Core Bytes",
        "paged": "Pool Paged Bytes", "nonpaged": "Pool Nonpaged Bytes",
        "page_reads_s": "Page Reads/sec", "pages_in_s": "Pages Input/sec",
        "pages_out_s": "Pages Output/sec", "page_writes_s": "Page Writes/sec",
        "faults_s": "Page Faults/sec",
    },
    "Paging File(*)": {"pagefile_pct": "% Usage", "pagefile_peak_pct": "% Usage Peak"},
    "PhysicalDisk(*)": {
        "read_bps": "Disk Read Bytes/sec", "write_bps": "Disk Write Bytes/sec",
        "read_iops": "Disk Reads/sec", "write_iops": "Disk Writes/sec",
        "transfers": "Disk Transfers/sec", "disk_queue": "Current Disk Queue Length",
        "avg_queue": "Avg. Disk Queue Length", "transfer_s": "Avg. Disk sec/Transfer",
        "read_s": "Avg. Disk sec/Read", "write_s": "Avg. Disk sec/Write", "idle": "% Idle Time",
    },
    "Network Interface(*)": {
        "net_rx": "Bytes Received/sec", "net_tx": "Bytes Sent/sec", "net_link": "Current Bandwidth",
        "net_in_errors": "Packets Received Errors", "net_out_errors": "Packets Outbound Errors",
        "net_in_drops": "Packets Received Discarded", "net_out_drops": "Packets Outbound Discarded",
    },
}
COUNTERS = {k: f"\\{obj}\\{name}" for obj, items in _OBJECTS.items() for k, name in items.items()}
_GAUGES = {
    "requested_mhz", "parking", "thermal", "thermal_tenths", "queue", "uptime",
    "available", "free", "modified", "reserve", "normal", "core", "paged", "nonpaged",
    "pagefile_pct", "pagefile_peak_pct", "disk_queue", "net_link", "net_in_errors",
    "net_out_errors", "net_in_drops", "net_out_drops",
}


class PDH_FMT_COUNTERVALUE(ct.Structure):
    _fields_ = [("CStatus", U32), ("doubleValue", ct.c_double)]


class FILETIME(ct.Structure):
    _fields_ = [("low", U32), ("high", U32)]


class PDH_RAW_COUNTER(ct.Structure):
    _fields_ = [("CStatus", U32), ("TimeStamp", FILETIME), ("FirstValue", ct.c_int64),
                ("SecondValue", ct.c_int64), ("MultiCount", U32)]


class _FormattedItem(ct.Structure):
    _fields_ = [("name", WSTR), ("value", PDH_FMT_COUNTERVALUE)]


class _RawItem(ct.Structure):
    _fields_ = [("name", WSTR), ("value", PDH_RAW_COUNTER)]


PDH_MORE_DATA = 0x800007D2
PDH_FORMAT = 0x0200 | 0x8000  # DOUBLE | NOCAP100


def _pdh_array(call, raw):
    """Retry with a fresh sizing pass when wildcard instances arrive during collection."""
    typ = _RawItem if raw else _FormattedItem
    for _ in range(5):
        size, count = U32(), U32()
        rc = call(ct.byref(size), ct.byref(count), None)
        if not rc and not size.value:
            return {}
        if rc not in (0, PDH_MORE_DATA):
            raise OSError(f"size 0x{rc:08x}")
        if not 0 < size.value <= 32 * MIB:
            raise ValueError("invalid PDH array size")
        buf = ct.create_string_buffer(size.value)
        rc = call(ct.byref(size), ct.byref(count), buf)
        if rc == PDH_MORE_DATA:
            continue
        if rc:
            raise OSError(f"read 0x{rc:08x}")
        if count.value * ct.sizeof(typ) > len(buf):
            raise ValueError("truncated PDH array")
        rows = (typ * count.value).from_buffer(buf)
        # Each nested ctypes value retains its buffer through _b_base_ until decoded.
        return {row.name: row.value for row in rows if row.name is not None}
    raise ValueError("unstable PDH array size")


class CpuPdh:
    """An independent CPU query. Never retain native array values between ticks."""
    def __init__(self):
        lib = _library("pdh")
        open_query = _bind(lib, "PdhOpenQueryW", U32, WSTR, SIZE, ct.POINTER(PTR))
        add = _bind(lib, "PdhAddEnglishCounterW", U32, PTR, WSTR, SIZE, ct.POINTER(PTR))
        self._close = _bind(lib, "PdhCloseQuery", U32, PTR)
        self._collect = _bind(lib, "PdhCollectQueryData", U32, PTR)
        self._formatted = _bind(lib, "PdhGetFormattedCounterValue", U32, PTR, U32, OUT32, PTR)
        self._formatted_array = _bind(lib, "PdhGetFormattedCounterArrayW", U32, PTR, U32, OUT32, OUT32, PTR)
        self._raw = _bind(lib, "PdhGetRawCounterValue", U32, PTR, OUT32, PTR)
        self._raw_array = _bind(lib, "PdhGetRawCounterArrayW", U32, PTR, OUT32, OUT32, PTR)
        self.query = PTR()
        self.handles = {}
        self.missing = []
        self.previous = {}
        code = open_query(None, 0, ct.byref(self.query))
        if code:
            raise OSError(f"PdhOpenQueryW 0x{code:08x}")
        try:
            for key, path in COUNTERS.items():
                handle = PTR()
                code = add(self.query, path, 0, ct.byref(handle))
                if code:
                    self.missing.append(f"{path} add 0x{code:08x}")
                else:
                    self.handles[key] = handle
        except BaseException:
            self.close()
            raise

    def close(self):
        if self.query:
            self._close(self.query)
            self.query = None

    def _read(self, handle, array, raw=False):
        if array:
            if raw:
                return _pdh_array(lambda *args: self._raw_array(handle, *args), True)
            return _pdh_array(lambda *args: self._formatted_array(handle, PDH_FORMAT, *args), False)
        if raw:
            data = PDH_RAW_COUNTER()
            rc = self._raw(handle, None, ct.byref(data))
        else:
            data = PDH_FMT_COUNTERVALUE()
            rc = self._formatted(handle, PDH_FORMAT, None, ct.byref(data))
        if rc:
            raise OSError(f"read 0x{rc:08x} CStatus=0x{data.CStatus:08x}")
        return {"": data}

    def sample(self, lines, errors):
        errors.extend(self.missing)
        values = {}
        priming = not self.previous
        code = self._collect(self.query)
        if code:
            self.previous.clear()
            raise OSError(f"PdhCollectQueryData 0x{code:08x}")
        for key, handle in self.handles.items():
            path = COUNTERS[key]
            formatted = {}
            try:
                formatted = self._read(handle, "*" in path)
                if not formatted:
                    errors.append(f"{path}: no instances")
            except (OSError, ValueError) as exc:
                errors.append(f"{path} {exc}")
            valid = values[key] = {}
            previous = self.previous.get(key, ())
            changed = bool(previous) and formatted.keys() != previous
            for name, item in formatted.items():
                value = item.doubleValue
                if item.CStatus not in (0, 1) or not math.isfinite(value) or value < 0:
                    errors.append(f"{path} {name} invalid {value:g} CStatus=0x{item.CStatus:08x}")
                elif key in _GAUGES or (name in previous and not (changed and name == "_Total")):
                    valid[name] = value
            # A first-sample rate may report an error even for a scalar. A
            # successful collect still established that scalar's baseline.
            self.previous[key] = set(formatted) if "*" in path else {""}
            if lines is None:
                continue
            lines.append(path)
            try:
                raw = self._read(handle, "*" in path, True)
            except (OSError, ValueError) as exc:
                errors.append(f"{path} raw {exc}")
                raw = {}
            for name in sorted(formatted.keys() | raw.keys()):
                item = formatted.get(name)
                detail = (f"formatted={item.doubleValue:g} CStatus=0x{item.CStatus:08x}"
                          if item is not None else "formatted=-")
                if name in raw:
                    r = raw[name]
                    stamp = (r.TimeStamp.high << 32) | r.TimeStamp.low
                    detail += (f" raw={r.FirstValue}/{r.SecondValue} FILETIME={stamp}"
                               f" MultiCount={r.MultiCount} CStatus=0x{r.CStatus:08x}")
                lines.append(f"  {name} {detail}")
        if priming:
            # PDH returns PDH_INVALID_DATA for a rate array until two collections.
            # Gauge arrays enumerate the same object's baseline instances.
            for obj, counters in _OBJECTS.items():
                if "*" not in obj:
                    continue
                names = {name for key in counters if key in _GAUGES for name in values.get(key, {})}
                for key in counters:
                    if key not in _GAUGES and not self.previous.get(key):
                        self.previous[key] = names
        return values


def _value(values, key, name=""):
    return values.get(key, {}).get(name)


def ram_summary(mem, perf, values, files):
    def in_bytes(name):
        if perf.get("PageSize") and name in perf:
            return perf[name] * perf["PageSize"]

    total = mem.get("ullTotalPhys", in_bytes("PhysicalTotal"))
    available = mem.get("ullAvailPhys", in_bytes("PhysicalAvailable"))
    if available is None:
        available = _value(values, "available")
    used = total - available if total and available is not None and 0 <= available <= total else None
    free, modified = _value(values, "free"), _value(values, "modified")
    lists = [_value(values, k) for k in ("reserve", "normal", "core")]
    in_use = standby = None
    if used is not None and all(v is not None and v >= 0 for v in lists + [free, modified]):
        candidate = sum(lists)
        # Native and PDH gauges aren't atomic. Reject large discrepancies.
        if (candidate + free + modified <= total
                and abs(candidate + free - available) <= total * 0.01):
            standby = candidate
            in_use = total - standby - free - modified
    pagefile_total = sum(f["capacity"] for f in files) if files is not None else None
    pagefile_used = sum(f["used"] for f in files) if files is not None else None
    percent = 100 * pagefile_used / pagefile_total if pagefile_total else _value(values, "pagefile_pct", "_Total")
    return dict(total=total, available=available, used=used, in_use=in_use, standby=standby,
                free=free, modified=modified, commit=in_bytes("CommitTotal"),
                commit_limit=in_bytes("CommitLimit"), commit_peak=in_bytes("CommitPeak"),
                paged=values.get("paged", {}).get("", in_bytes("KernelPaged")),
                nonpaged=values.get("nonpaged", {}).get("", in_bytes("KernelNonpaged")),
                pagefile_pct=percent, pagefile_used=pagefile_used, pagefile_total=pagefile_total,
                pagefile_peak_pct=_value(values, "pagefile_peak_pct", "_Total"),
                page_reads_s=_value(values, "page_reads_s"), pages_in_s=_value(values, "pages_in_s"),
                compressed=None)


def disk_summary(values):
    disks = sorted({name for key in _OBJECTS["PhysicalDisk(*)"] for name in values.get(key, {})
                    if name.casefold() != "_total"})

    def aggregate(key):
        data = values.get(key, {})
        if "_Total" in data:
            return data["_Total"]
        if disks and all(d in data for d in disks):
            return sum(data[d] for d in disks)

    def weighted(latency, weight):
        if not disks:
            value = _value(values, latency, "_Total")
            return 1000 * value if value is not None and aggregate(weight) else None
        amount = operations = 0
        for disk in disks:
            rate, seconds = _value(values, weight, disk), _value(values, latency, disk)
            if rate is None or (rate and seconds is None):
                return None
            if rate:
                amount += rate * seconds
                operations += rate
        if operations:
            return 1000 * amount / operations

    activity = {d: 100 - v for d, v in values.get("idle", {}).items() if d in disks and 0 <= v <= 100}
    busiest = max(activity, key=activity.get, default=None)
    return dict(read_bps=aggregate("read_bps"), write_bps=aggregate("write_bps"),
                read_iops=aggregate("read_iops"), write_iops=aggregate("write_iops"),
                disk_queue=aggregate("disk_queue"), avg_queue=aggregate("avg_queue"),
                read_ms=weighted("read_s", "read_iops"), write_ms=weighted("write_s", "write_iops"),
                latency_ms=weighted("transfer_s", "transfers"),
                busiest_disk=busiest, active_pct=activity.get(busiest))


def _acpi(values):
    zones = {}
    for key, divisor in (("thermal", 1), ("thermal_tenths", 10)):
        for name, value in values.get(key, {}).items():
            if value > 0 and name != "_Total":
                zones[name] = value / divisor - 273.15
    return zones


def cpu_summary(topology, labels, sets, values, errors):
    result = {k: _value(values, k, "_Total") for k in _OBJECTS["Processor Information(*)"]}
    names = {n for key in _OBJECTS["Processor Information(*)"] for n in values.get(key, {})}
    mapping = processor_instances(names, topology, labels)
    if names and not mapping:
        errors.append("Processor Information: instance names could not be mapped to active masks")
    cells = []
    for key, label in labels.items():
        name = mapping.get(key)
        parked = sets.get(key, {}).get("parked")
        status = _value(values, "parking", name)
        if parked is None and status in (0, 1):
            parked = bool(status)
        cells.append(dict(group=key[0], index=key[1], label=label, parked=parked,
                          busy=_value(values, "busy", name), actual_mhz=_value(values, "actual_mhz", name)))
    known = cells and all(cell["parked"] is not None for cell in cells)
    result["parked"] = sum(cell["parked"] for cell in cells) if known else None
    result["lps"] = tuple(cells)
    # A requested clock is not a verified nominal frequency, especially on
    # heterogeneous cores. Keep actual_mhz unavailable when the counter is absent.
    result["cpu_temp"] = None
    result["acpi_temp"] = max(_acpi(values).values(), default=None)
    return result


class _Virtualization:
    """One optional, bounded, hidden CIM request outside the sampling path."""

    # Hypervisor and VBS are boot properties. Reuse a completed probe across
    # tab switches and pause/resume instead of spawning PowerShell each time.
    completed = None

    def __init__(self):
        self.result = None, None
        self.error = None
        self.thread = None
        if self.completed is not None:
            self.result = self.completed
            return
        self.cancel = threading.Event()
        self.thread = threading.Thread(target=self._read, name="CPUWatch CIM", daemon=True)
        self.thread.start()

    def _read(self):
        exe = os.path.join(os.environ["SystemRoot"], r"System32\WindowsPowerShell\v1.0\powershell.exe")
        script = (
            "$ErrorActionPreference='SilentlyContinue';"
            "$h=(Get-CimInstance -ClassName Win32_ComputerSystem -Property HypervisorPresent "
            "-OperationTimeoutSec 2).HypervisorPresent;"
            "$v=(Get-CimInstance -Namespace root/Microsoft/Windows/DeviceGuard -ClassName Win32_DeviceGuard "
            "-Property VirtualizationBasedSecurityStatus -OperationTimeoutSec 2).VirtualizationBasedSecurityStatus;"
            "@{h=$h;v=$v}|ConvertTo-Json -Compress"
        )
        try:
            with subprocess.Popen([exe, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  creationflags=subprocess.CREATE_NO_WINDOW) as proc:
                deadline = time.monotonic() + 6
                while not self.cancel.is_set() and time.monotonic() < deadline:
                    try:
                        data, _ = proc.communicate(timeout=0.2)
                    except subprocess.TimeoutExpired:
                        continue
                    info = json.loads(data)
                    vbs = {0: "Disabled", 1: "Enabled, off", 2: "Running"}.get(info.get("v"))
                    self.result = info["h"] if isinstance(info.get("h"), bool) else None, vbs
                    type(self).completed = self.result
                    return
                proc.kill()
                proc.communicate()
                self.error = "CIM probe timed out"
        except (OSError, ValueError, KeyError, TypeError, AttributeError, subprocess.SubprocessError):
            self.error = "CIM virtualization status unavailable"

    def close(self):
        if self.thread is not None:
            self.cancel.set()
            self.thread.join(timeout=0.5)


def _attempt(errors, source, read, default=None):
    try:
        return read()
    except (OSError, ValueError, AttributeError, ct.ArgumentError, ImportError) as exc:
        errors.append(f"{source}: {exc}")
        return default


def _display(value):
    return "-" if value is None else str(value)


def _describe(item):
    return " ".join(f"{k}={_display(v)}" for k, v in item.items())


def _topology_lines(topology):
    for category, items in topology.items():
        for i, item in enumerate(items):
            attrs = {k: v for k, v in item.items() if k not in ("masks", "mask")}
            masks = item.get("masks", ())
            if "mask" in item:
                masks = ((item["group"], item["mask"]),)
            bits = " ".join(f"G{g}=0x{mask:x}" for g, mask in masks)
            yield f"  {category}[{i}] {_describe(attrs)} {bits}"


class SystemCollector:
    """Owned by one CPU session. All snapshot fields are detached Python data."""

    def __init__(self, virtualization=True):
        self.virtualization = virtualization
        self.pdh = self.cim = None
        self.logical = None
        self.opened = False

    def open(self):
        if self.opened:
            return
        errors = self.errors = []
        self.kernel = _attempt(errors, "kernel32", lambda: _library("kernel32"))
        self.psapi = _attempt(errors, "psapi", lambda: _library("psapi"))
        self.power = _attempt(errors, "powrprof", lambda: _library("powrprof"))
        self.ip = _attempt(errors, "iphlpapi", lambda: _library("iphlpapi"))
        host = _attempt(errors, "GetComputerNameW", lambda: _host(self.kernel))
        brand, base = _attempt(errors, "ProcessorNameString", _identity, (None, None))
        admin = _attempt(errors, "IsUserAnAdmin",
                         lambda: bool(_bind(_library("shell32"), "IsUserAnAdmin", U32)()))
        logical = _attempt(errors, "GetActiveProcessorCount",
                           lambda: _bind(self.kernel, "GetActiveProcessorCount", U32, U16)(0xffff))
        groups = _attempt(errors, "GetActiveProcessorGroupCount",
                          lambda: _bind(self.kernel, "GetActiveProcessorGroupCount", U16)())
        self.topology = _attempt(errors, "GetLogicalProcessorInformationEx", self._topology, parse_topology(b""))
        summary = topology_summary(self.topology, brand, logical, groups)
        if not summary["logical"]:
            summary["logical"] = os.cpu_count()
        self.logical = summary["logical"]
        self.labels = summary.pop("labels")
        self.identity = dict(host=host, brand=brand, base_mhz=base, admin=admin, **summary)
        self.network = NetworkRates()
        self.pdh = _attempt(errors, "PDH", CpuPdh)
        self.cim_pending = self.virtualization and os.name == "nt"
        self.opened = True

    def _start_cim(self):
        if self.cim_pending:
            self.cim_pending = False
            self.cim = _attempt(self.errors, "CIM", _Virtualization)

    def _interfaces(self, errors, raw=False):
        rows = _attempt(errors, "GetIfTable2", lambda: _adapters(self.ip, raw))
        if rows is not None:
            return rows, "GetIfTable2 / physical rates by LUID, fastest active physical receive link"
        note = "psutil network fallback / physical interfaces estimated by name and link address"
        errors.append(note)
        return _attempt(errors, "psutil network", _psutil_adapters, []), note

    def _topology(self):
        get = _bind(self.kernel, "GetLogicalProcessorInformationEx", U32, U32, PTR, OUT32)
        return parse_topology(_query_buffer(lambda buf, _, length: get(0xffff, buf, length)))

    def _cpu_sets(self):
        get = _bind(self.kernel, "GetSystemCpuSetInformation", U32, PTR, U32, OUT32, PTR, U32)
        return parse_cpu_sets(_query_buffer(lambda buf, size, length: get(buf, size, length, None, 0)))

    def _memory(self):
        memory = MEMORYSTATUSEX(ct.sizeof(MEMORYSTATUSEX))
        _check(_bind(self.kernel, "GlobalMemoryStatusEx", U32, PTR)(ct.byref(memory)))
        return _fields(memory)

    def _performance(self):
        perf = PERFORMANCE_INFORMATION(ct.sizeof(PERFORMANCE_INFORMATION))
        _check(_bind(self.psapi, "GetPerformanceInfo", U32, PTR, U32)(ct.byref(perf), ct.sizeof(perf)))
        return _fields(perf)

    def prime(self):
        """Discard prior deltas on activation, resumption or a prolonged gap."""
        if not self.opened:
            raise RuntimeError("SystemCollector is closed")
        self._start_cim()
        errors = []
        if self.pdh:
            self.pdh.previous.clear()
            _attempt(errors, "PDH", lambda: self.pdh.sample(None, errors))
        self.network = NetworkRates()
        interfaces, _ = self._interfaces(errors)
        self.network.sample(interfaces, time.perf_counter())

    def sample(self, raw=False):
        if not self.opened:
            raise RuntimeError("SystemCollector is closed")
        start = time.perf_counter_ns()
        self._start_cim()
        errors = self.errors.copy()
        counters = [] if raw else None
        values = {}
        if self.pdh:
            values = _attempt(errors, "PDH", lambda: self.pdh.sample(counters, errors), {})
        mem = _attempt(errors, "GlobalMemoryStatusEx", self._memory, {})
        perf = _attempt(errors, "GetPerformanceInfo", self._performance, {})
        files = None
        if perf.get("PageSize"):
            files = _attempt(errors, "EnumPageFilesW", lambda: _pagefiles(self.psapi, perf["PageSize"]))
        adapters, net_source = self._interfaces(errors, raw)
        result = self.identity.copy()
        result["network_source"] = net_source
        result.update(self.network.sample(adapters, time.perf_counter()))
        sets = _attempt(errors, "GetSystemCpuSetInformation", self._cpu_sets, {})
        labels = _checked_labels(self.labels, sets, result, errors)
        result.update(cpu_summary(self.topology, labels, sets, values, errors))
        result.update(ram_summary(mem, perf, values, files))
        result.update(disk_summary(values))
        guid, plan = _attempt(errors, "PowerGetActiveScheme", lambda: _power_plan(self.kernel, self.power),
                              (None, None))
        uptime = _attempt(errors, "GetTickCount64", lambda: _bind(self.kernel, "GetTickCount64", U64)() / 1000)
        hypervisor, vbs = self.cim.result if self.cim else (None, None)
        if self.cim and self.cim.error:
            errors.append(self.cim.error)
        result.update(context_s=_value(values, "context_s"), calls_s=_value(values, "calls_s"),
                      queue=_value(values, "queue"), processes=perf.get("ProcessCount"),
                      threads=perf.get("ThreadCount"), handles=perf.get("HandleCount"),
                      uptime=uptime if uptime is not None else _value(values, "uptime"),
                      plan=plan, hypervisor=hypervisor, vbs=vbs)
        lines = []
        if raw:
            lines.extend(("CPU identity / GetComputerNameW, registry ProcessorNameString and ~MHz (CPU 0), active groups",
                          _describe(self.identity), "GetLogicalProcessorInformationEx / RelationAll"))
            lines.extend(_topology_lines(self.topology))
            lines.append("GetSystemCpuSetInformation")
            lines.extend("  " + _describe(r) for r in sets.values())
            lines.append(f"PowerGetActiveScheme / PowerReadFriendlyName: {guid or '-'}  {plan or '-'}")
            lines.append("CallNtPowerInformation / ProcessorInformation")
            if self.logical:
                info = _attempt(errors, "CallNtPowerInformation",
                                lambda: _power_info(self.power, self.logical), [])
                lines.extend("  " + _describe(row) for row in info)
            lines.append(f"CIM HypervisorPresent={_display(hypervisor)} VirtualizationBasedSecurityStatus={_display(vbs)}")
            lines.append(f"Uptime (s) GetTickCount64={_display(uptime)}")
            lines.extend(("GlobalMemoryStatusEx / MEMORYSTATUSEX", "  " + _describe(mem),
                          "GetPerformanceInfo / PERFORMANCE_INFORMATION (counts in pages)", "  " + _describe(perf),
                          "EnumPageFilesW (bytes)"))
            lines.extend("  " + _describe(f) for f in files or ())
            if result["in_use"] is None:
                lines.append("RAM composition unavailable or inconsistent, using used/available")
            else:
                lines.append(f"RAM composition (bytes) in_use={result['in_use']} standby={result['standby']} "
                             f"modified={result['modified']} free={result['free']}")
            lines.append(net_source)
            for row in adapters:
                lines.append(f"  selected={bool(physical(row))} LUID={_display(row.get('InterfaceLuid'))} "
                             f"{_display(row.get('InterfaceGuid'))} {row['Alias']} / {_display(row.get('Description'))}")
                line = "    "
                for key, value in row.items():
                    if key in ("Alias", "Description", "InterfaceLuid", "InterfaceGuid", "_mac"):
                        continue
                    field = f"{key}={_display(value)} "
                    if len(line) + len(field) > 160:
                        lines.append(line.rstrip())
                        line = "    "
                    line += field
                lines.append(line.rstrip())
            lines.append("ACPI thermal zones (C) " + (_describe(_acpi(values)) or "-"))
            lines.append("PDH / English paths, formatted and raw readings")
            lines.extend(counters)
            lines.append("Diagnostics")
            lines.append(f"System collector {(time.perf_counter_ns() - start)/1e6:.2f} ms")
        result.update(raw=tuple(lines), diagnostics=tuple(errors))
        return result

    def close(self):
        if self.pdh:
            self.pdh.close()
            self.pdh = None
        if self.cim:
            self.cim.close()
            self.cim = None
        self.opened = False
