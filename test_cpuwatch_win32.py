"""Portable native-layout fixtures and one read-only Windows integration test."""

import ctypes as ct
import json
import os
import struct
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import cpuwatch_win32 as w


def affinities(kind, *pairs, efficiency=0, level=3, size=32 * w.MIB, node=0, old=False):
    row = bytearray(40 if kind == 2 else 32)
    if kind == 2:
        struct.pack_into("<BBHII", row, 8, level, 16, 64, size, 0)
    elif kind in (1, 6):
        struct.pack_into("<I", row, 8, node)
    else:
        row[8] = int(any(mask.bit_count() > 1 for g, mask in pairs))
        row[9] = efficiency
    if not old:
        struct.pack_into("<H", row, len(row)-2, len(pairs))
    for group, mask in pairs:
        row.extend(struct.pack("<QH6x", mask, group))
    struct.pack_into("<II", row, 0, kind, len(row))
    return row


def groups(*masks):
    count = len(masks)
    row = bytearray(struct.pack("<IIHH20x", 4, 32 + 48 * count, count, count))
    for mask in masks:
        row.extend(struct.pack("<BB38xQ", 64, mask.bit_count(), mask))
    return row


class NativeLayouts(unittest.TestCase):
    def test_raw_filetime_and_natural_alignment(self):
        self.assertEqual(ct.sizeof(w.MEMORYSTATUSEX), 64)
        self.assertEqual(ct.sizeof(w.PROCESSOR_POWER_INFORMATION), 24)
        self.assertEqual(w.PDH_RAW_COUNTER.TimeStamp.offset, 4)
        if ct.sizeof(ct.c_void_p) == 8:
            self.assertEqual(ct.sizeof(w.PERFORMANCE_INFORMATION), 104)
            self.assertEqual(w.PERFORMANCE_INFORMATION.CommitTotal.offset, 8)
            self.assertEqual(w.PERFORMANCE_INFORMATION.PageSize.offset, 80)
            self.assertEqual(w._Service.pid.offset, 44)
            self.assertEqual(w.PDH_RAW_COUNTER.FirstValue.offset, 16)
            self.assertEqual(w.PDH_RAW_COUNTER.SecondValue.offset, 24)
            self.assertEqual(w.PDH_RAW_COUNTER.MultiCount.offset, 32)
            self.assertEqual(ct.sizeof(w.PDH_RAW_COUNTER), 40)
            self.assertEqual(w.MIB_IF_TABLE2.table.offset, 8)
            self.assertEqual(w.MIB_IF_ROW2.InOctets.offset, 1208)
            self.assertEqual(ct.sizeof(w.MIB_IF_ROW2), 1352)

    def test_retry_changed_required_length(self):
        def reader(buf, size, length):
            if size < 16:
                length._obj.value = size + 8
                return False
            buf[0] = 0x41
            length._obj.value = 1
            return True
        with patch.object(ct, "get_last_error", return_value=122, create=True):
            self.assertEqual(w._query_buffer(reader), b"A")
            with self.assertRaisesRegex(ValueError, "unstable"):
                w._query_buffer(lambda *args: False)

    def test_bad_size_and_short_masks(self):
        for data in (b"a", bytes(8), struct.pack("<II", 0, 200), bytes([0, 0, 0, 0, 8, 0, 0, 0]),
                     struct.pack("<II22xH", 0, 32, 2), struct.pack("<IIHH20x", 4, 32, 2, 2)):
            with self.assertRaises(ValueError):
                w.parse_topology(data, 8)
        with self.assertRaises(ValueError):
            w.parse_cpu_sets(struct.pack("<II", 8, 0))
        self.assertEqual(w.parse_topology(struct.pack("<II", 100, 8))["cores"], [])

    def test_cpu_set_identity_and_parked_bit(self):
        row = struct.pack("<IIIH6B12x", 32, 0, 789, 3, 7, 3, 1, 5, 4, 3)
        result = w.parse_cpu_sets(row)[(3, 7)]
        self.assertEqual(result, dict(id=789, group=3, index=7, core=3, llc=1, numa=5,
                                      efficiency=4, flags=3, parked=True))
        with self.assertRaisesRegex(ValueError, "duplicate"):
            w.parse_cpu_sets(row + row)


class Topology(unittest.TestCase):
    def test_conflicting_cpu_set_classes_disable_hybrid_claims(self):
        sets = {(0, 0): {"efficiency": 0}, (0, 1): {"efficiency": 1}}
        result = {"p_cores": 1, "e_cores": 1}
        errors = []
        labels = w._checked_labels({(0, 0): "P", (0, 1): "E"}, sets, result, errors)
        self.assertEqual(set(labels.values()), {"G0"})
        self.assertIsNone(result["p_cores"])
        self.assertTrue(errors)

    def test_hybrid_by_class_including_smt(self):
        for p, e, smt in ((6, 8, 1), (8, 4, 2)):
            with self.subTest(p=p):
                logical = p * smt + e
                rows = groups((1 << logical)-1)
                # Number the E cores first to catch numbering-based guesses.
                for i in range(e):
                    rows += affinities(0, (0, 1 << i), efficiency=2)
                for i in range(p):
                    rows += affinities(0, (0, ((1 << smt)-1) << (e + i*smt)), efficiency=5)
                topology = w.parse_topology(rows, 8)
                summary = w.topology_summary(topology, "Intel(R) Core")
                self.assertEqual((summary["p_cores"], summary["e_cores"]), (p, e))
                self.assertEqual((summary["cores"], summary["logical"]), (p + e, logical))
                self.assertEqual(list(summary["labels"].values()), ["E"] * e + ["P"] * (p * smt))
                self.assertIsNone(w.topology_summary(topology, "Unknown")["p_cores"])
                self.assertIsNone(w.topology_summary(topology, "Intel", logical+1)["p_cores"])

    def test_dual_l3_smt_no_die_assumptions(self):
        rows = groups(0xffffffff)
        for i in range(16):
            rows += affinities(0, (0, 3 << (2 * i)))
        rows += affinities(2, (0, 0xffff0000), old=True)
        rows += affinities(2, (0, 0xffff))
        rows += affinities(2, (0, 3), level=2, size=w.MIB)
        rows += affinities(1, (0, 0xffffffff), old=True)
        rows += affinities(3, (0, 0xffffffff))
        topology = w.parse_topology(rows, 8)
        result = w.topology_summary(topology, "AMD Ryzen")
        self.assertEqual((result["cores"], result["logical"], result["sockets"], result["numa"]),
                         (16, 32, 1, 1))
        self.assertEqual((result["l3_bytes"], result["l3_domains"]), (64 * w.MIB, 2))
        self.assertEqual(list(result["labels"].values()), ["L3-0"] * 16 + ["L3-1"] * 16)
        self.assertEqual(topology["dies"], [])
        self.assertTrue(topology["cores"][0]["smt"])

    def test_multigroup_masks_and_numa_ordinals(self):
        rows = groups(3, 5) + affinities(6, (0, 3), (1, 5), node=7)
        rows += affinities(5, (0, 3), (1, 5))
        rows += affinities(3, (0, 3), (1, 5))
        topology = w.parse_topology(rows, 8)
        result = w.topology_summary(topology, "AMD")
        self.assertEqual(result["groups"], 2)
        self.assertEqual(len(topology["dies"]), 1)
        self.assertEqual(topology["sockets"][0]["masks"], ((0, 3), (1, 5)))
        names = ["_Total", "7,_Total", "7,3", "7,2", "7,0", "7,1"]
        self.assertEqual(w.processor_instances(names, topology, result["labels"]),
                         {(0, 0): "7,0", (0, 1): "7,1", (1, 0): "7,2", (1, 2): "7,3"})
        self.assertEqual(w.processor_instances(names[:-1], topology, result["labels"]), {})

    def test_numeric_order_total_not_lp_average_and_parking(self):
        topology = w.parse_topology(groups(0xffff), 8)
        labels = w.topology_summary(topology, "AMD")["labels"]
        data = {name: float(name.split(",")[1]) for name in sorted(f"0,{i}" for i in range(16))}
        data.update({"_Total": 75, "0,_Total": 25})
        result = w.cpu_summary(topology, labels, {(0, 3): dict(parked=True)},
                               dict(busy=data, parking={k: 0 for k in data}), [])
        self.assertEqual([r["busy"] for r in result["lps"]], list(range(16)))
        self.assertEqual(result["busy"], 75)
        self.assertEqual(result["parked"], 1)
        self.assertIsNone(result["actual_mhz"])

    def test_acpi_is_not_package(self):
        values = {"thermal": {"a": 300, "b": 0}, "thermal_tenths": {"a": 3014}}
        result = w.cpu_summary(w.parse_topology(b""), {}, {}, values, [])
        self.assertAlmostEqual(result["acpi_temp"], 28.25)
        self.assertIsNone(result["cpu_temp"])


class Memory(unittest.TestCase):
    def setUp(self):
        self.perf = dict(CommitTotal=2, CommitLimit=12, CommitPeak=5, PageSize=4096, KernelNonpaged=4)
        self.mem = dict(ullTotalPhys=2048*w.MIB, ullAvailPhys=700*w.MIB)
        self.values = {k: {"": v*w.MIB} for k, v in dict(free=200, modified=10, reserve=200,
                                                        normal=250, core=50).items()}

    def test_valid_buckets_and_separate_pagefile(self):
        files = [dict(capacity=100, used=25), dict(capacity=300, used=15)]
        result = w.ram_summary(self.mem, self.perf, self.values, files)
        self.assertEqual(result["standby"], 500*w.MIB)
        self.assertEqual(result["in_use"], 1338*w.MIB)
        self.assertEqual(result["used"], 1348*w.MIB)
        self.assertEqual(result["commit"], 8192)
        self.assertEqual(result["commit_limit"], 12*4096)
        self.assertEqual(result["nonpaged"], 4*4096)
        self.assertEqual(result["pagefile_pct"], 10)
        self.assertEqual(result["pagefile_used"], 40)
        self.assertIsNone(result["compressed"])

    def test_inconsistent_or_unavailable_buckets(self):
        for value in ({}, {"": 300*w.MIB}, {"": 4000*w.MIB}):
            self.values["normal"] = value
            result = w.ram_summary(self.mem, self.perf, self.values, None)
            self.assertIsNone(result["standby"])
            self.assertIsNone(result["in_use"])
            self.assertIsNone(result["pagefile_pct"])
            self.assertEqual(result["used"], 1348*w.MIB)

    def test_native_pages_fallback(self):
        result = w.ram_summary({}, dict(self.perf, PhysicalTotal=10, PhysicalAvailable=3),
                               dict(pagefile_pct={"_Total": 4}), None)
        self.assertEqual(result["used"], 7*4096)
        self.assertEqual(result["pagefile_pct"], 4)
        self.assertIsNone(result["pagefile_total"])


class StorageAndNetwork(unittest.TestCase):
    def test_per_disk_activity_and_weighted_latency(self):
        data = dict(read_bps={"a": 50, "b": 50, "_Total": 100}, write_bps={"a": 25, "b": 20},
                    disk_queue={"a": 2, "b": 1}, idle={"a": 95, "b": 25, "_Total": 2},
                    transfers={"a": 10, "b": 30}, transfer_s={"a": .1, "b": .2, "_Total": 1},
                    read_iops={"a": 0, "b": 5}, read_s={"b": .002})
        result = w.disk_summary(data)
        self.assertEqual(result["read_bps"], 100)
        self.assertEqual(result["write_bps"], 45)
        self.assertEqual(result["disk_queue"], 3)
        self.assertEqual((result["busiest_disk"], result["active_pct"]), ("b", 75))
        self.assertAlmostEqual(result["latency_ms"], 175)
        self.assertAlmostEqual(result["read_ms"], 2)
        self.assertIsNone(result["write_ms"])

    def test_no_zero_fabrication(self):
        data = dict(idle={"a": 120, "b": -1}, transfers={"a": 1}, transfer_s={"b": .05})
        result = w.disk_summary(data)
        for key in ("active_pct", "busiest_disk", "latency_ms", "read_bps"):
            self.assertIsNone(result[key])

    @staticmethod
    def interface(**kw):
        row = dict(InterfaceLuid=1, InterfaceGuid="guid", Description="Ethernet", OperStatus=1,
                   Type=6, InterfaceAndOperStatusFlags=5, InOctets=40, OutOctets=60, ReceiveLinkSpeed=1000)
        return {**row, **kw}

    def test_replacement_disappearance_and_reset(self):
        net = w.NetworkRates()
        self.assertIsNone(net.sample([self.interface()], 1)["rx_bps"])
        row = self.interface(InOctets=50, OutOctets=100)
        self.assertEqual(net.sample([row], 3), dict(rx_bps=5, tx_bps=20, link_bps=1000))
        self.assertIsNone(net.sample([self.interface()], 4)["tx_bps"])
        self.assertIsNone(net.sample([dict(row, InterfaceGuid="new")], 5)["rx_bps"])
        self.assertIsNone(net.sample([], 6)["rx_bps"])
        self.assertIsNone(net.sample([row], 7)["tx_bps"])
        self.assertIsNone(net.sample([row], 7)["tx_bps"])

    def test_virtual_interfaces_do_not_inflate_totals(self):
        net = w.NetworkRates()
        excluded = [self.interface(InterfaceLuid=i+2, **change) for i, change in enumerate((
            dict(Description="Hyper-V Virtual Ethernet Adapter"), dict(Description="VPN"),
            dict(Type=24), dict(Type=131), dict(InterfaceAndOperStatusFlags=0), dict(OperStatus=2)))]
        net.sample([self.interface()] + excluded, 1)
        current = [dict(r, InOctets=10000) for r in excluded]
        self.assertEqual(net.sample([self.interface(InOctets=90)] + current, 2)["rx_bps"], 50)

    def test_psutil_fallback_disclosed_and_reset_on_replacement(self):
        import psutil
        collector = w.SystemCollector()
        collector.ip = None
        net = w.NetworkRates()
        errors = []
        keys = ["Ethernet 2", "vEthernet", "VPN"]
        stats = {k: SimpleNamespace(isup=True, speed=1000) for k in keys}
        link = SimpleNamespace(family=psutil.AF_LINK, address="fixture")
        io = SimpleNamespace(bytes_recv=50, bytes_sent=75, errin=0, errout=0, dropin=0, dropout=0)
        with patch("psutil.net_io_counters", return_value=dict.fromkeys(keys, io)), \
                patch("psutil.net_if_addrs", return_value=dict.fromkeys(keys, [link])), \
                patch("psutil.net_if_stats", return_value=stats):
            rows, source = collector._interfaces(errors)
            self.assertIn("psutil", source)
            self.assertIn(source, errors)
            self.assertIsNone(net.sample(rows, 1)["rx_bps"])
            io.bytes_recv = 100
            rows, _ = collector._interfaces(errors)
            self.assertEqual(net.sample(rows, 2)["rx_bps"], 50)
            link.address = "replacement"
            rows, _ = collector._interfaces(errors)
            self.assertIsNone(net.sample(rows, 3)["rx_bps"])


class PerformanceCounters(unittest.TestCase):
    def test_english_paths_individual_missing_counter_and_close(self):
        funcs = {}

        def bind(lib, name, *args):
            def open_query(machine, data, target):
                target._obj.value = 1
                return 0

            def add(handle, path, data, target):
                return 0xC0000BB8 if path == w.COUNTERS["thermal"] else 0
            fn = dict(PdhOpenQueryW=open_query, PdhAddEnglishCounterW=add).get(name)
            funcs[name] = Mock(side_effect=fn)
            return funcs[name]

        with patch.object(w, "_library"), patch.object(w, "_bind", side_effect=bind):
            pdh = w.CpuPdh()
            pdh.close()
            pdh.close()
        self.assertEqual(funcs["PdhAddEnglishCounterW"].call_count, 54)
        funcs["PdhCloseQuery"].assert_called_once()
        self.assertIn("busy", pdh.handles)
        self.assertNotIn("thermal", pdh.handles)
        self.assertIn("0xc0000bb8", pdh.missing[0])
        self.assertTrue(w.PDH_FORMAT & 0x8000)

    def test_array_retry_no_truncation(self):
        calls = []
        label = ct.create_unicode_buffer("0,10")

        def query(size, count, buf):
            calls.append(1)
            size._obj.value = 128
            if len(calls) < 4:
                return w.PDH_MORE_DATA
            item = w._FormattedItem.from_buffer(buf)
            item.name = ct.cast(label, w.WSTR)
            item.value.doubleValue = 72.5
            count._obj.value = 1
            return 0
        self.assertEqual(w._pdh_array(query, False)["0,10"].doubleValue, 72.5)
        self.assertEqual(len(calls), 4)
        with self.assertRaisesRegex(OSError, "0xc0000bb8"):
            w._pdh_array(lambda *args: 0xc0000bb8, False)

    @staticmethod
    def query(*keys):
        pdh = w.CpuPdh.__new__(w.CpuPdh)
        pdh.missing = []
        pdh.handles = {key: key for key in keys}
        pdh._collect = Mock(return_value=0)
        pdh.query = 1
        pdh.previous = {}
        return pdh

    def test_new_data_invalid_status_utility_over_100_and_churn(self):
        pdh = self.query("utility")
        good = w.PDH_FMT_COUNTERVALUE(1, 115)
        bad = w.PDH_FMT_COUNTERVALUE(2, 88)
        pdh._read = Mock(return_value={"0,0": good, "0,1": bad, "_Total": w.PDH_FMT_COUNTERVALUE(0, 102)})
        errors = []
        self.assertFalse(pdh.sample(None, errors)["utility"])
        self.assertEqual(pdh.sample(None, errors)["utility"], {"0,0": 115, "_Total": 102})
        self.assertIn("CStatus=0x00000002", errors[0])
        pdh._read.return_value = {"0,2": good}
        self.assertFalse(pdh.sample(None, errors)["utility"])
        pdh._read.return_value = {"0,0": good}
        self.assertFalse(pdh.sample(None, errors)["utility"])
        self.assertEqual(pdh._read.call_count, 4)

    def test_total_delta_discarded_when_disk_membership_changes(self):
        pdh = self.query("read_bps")
        value = w.PDH_FMT_COUNTERVALUE(0, 1024)
        pdh._read = Mock(return_value={"a": value, "_Total": value})
        pdh.sample(None, [])
        pdh._read.return_value = {"b": value, "_Total": value}
        self.assertFalse(pdh.sample(None, [])["read_bps"])
        self.assertEqual(pdh.sample(None, [])["read_bps"]["_Total"], 1024)

    def test_priming_gauge_names_and_raw_only_on_demand(self):
        pdh = self.query("busy", "parking")
        record = {"0,0": w.PDH_FMT_COUNTERVALUE(0, 50)}
        raw = {"0,0": w.PDH_RAW_COUNTER(0, w.FILETIME(123, 1), 12, 34, 4)}
        pdh._read = Mock(side_effect=[OSError("no rate yet"), record, record, raw, record, raw])
        pdh.sample(None, [])
        self.assertEqual(pdh._read.call_count, 2)
        lines = []
        self.assertEqual(pdh.sample(lines, [])["busy"], {"0,0": 50})
        self.assertIn("raw=12/34 FILETIME=4294967419 MultiCount=4", lines[1])

    def test_optional_apis_absent(self):
        with patch.object(w, "_library", side_effect=OSError("unsupported")), \
                patch.object(w, "_identity", side_effect=OSError("no registry")), \
                patch.object(w, "_psutil_adapters", side_effect=OSError("unavailable")):
            collector = w.SystemCollector(virtualization=False)
            collector.open()
            collector.prime()
            frame = collector.sample(raw=True)
            collector.close()
        self.assertIsNone(frame["busy"])
        self.assertIsNone(frame["total"])
        self.assertIsNone(frame["rx_bps"])
        self.assertTrue(frame["diagnostics"])
        self.assertNotIn("None", "\n".join(frame["raw"]))
        json.dumps(frame)

    def test_cim_once_only_after_activation(self):
        with patch.object(w, "_library", side_effect=OSError("unsupported")), \
                patch.object(w, "_identity", side_effect=OSError("no registry")), \
                patch.object(w, "_psutil_adapters", return_value=[]), \
                patch.object(w, "_Virtualization") as cim:
            collector = w.SystemCollector()
            collector.open()
            cim.assert_not_called()
            collector.cim_pending = True
            collector.prime()
            collector.prime()
            collector.close()
            cim.assert_called_once()
            cim.return_value.close.assert_called_once()


@unittest.skipUnless(os.name == "nt", "Requires Windows")
class WindowsReadOnly(unittest.TestCase):
    def test_collector_detached_and_reprimed(self):
        system = w.SystemCollector(virtualization=False)
        try:
            system.open()
            system.prime()
            time.sleep(.1)
            raw = system.sample(raw=True)
            self.assertGreater(raw["logical"], 0)
            self.assertGreater(raw["total"], 0)
            self.assertGreater(raw["processes"], 0)
            self.assertIn("GetLogicalProcessorInformationEx", "\n".join(raw["raw"]))
            json.dumps(raw, allow_nan=False)
            system.prime()
            normal = system.sample()
            self.assertEqual(normal["raw"], ())
            self.assertTrue(raw["raw"])
        finally:
            system.close()
            system.close()


if __name__ == "__main__":
    unittest.main()
