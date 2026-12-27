"""Unit tests and micro-benchmark for gpuwatch_history.FlightRecorder."""

import os
from pathlib import Path
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest import mock

import gpuwatch_history as hist
from gpuwatch_history import (
    DEFAULT_HIGH_RES_SECONDS,
    DEFAULT_MAX_DB_BYTES,
    DEFAULT_ROLLUP_BUCKET_SECONDS,
    DEFAULT_ROLLUP_SECONDS,
    FlightRecorder,
    KEYFRAME_INTERVAL,
    SCHEMA_VERSION,
    default_record_path,
    diff_frames,
    find_baseline_entry,
)

MIB = 1024 * 1024
GIB = 1024 * MIB


def _cpu_row(
    pid,
    name,
    *,
    created=1000.0,
    cpu=0.0,
    kernel=0.0,
    mem=50 * MIB,
    ws=60 * MIB,
    commit=70 * MIB,
    threads=4,
    handles=120,
    io=0.0,
    read=0.0,
    write=0.0,
    hard=0.0,
    exe=None,
    cmdline=None,
    stack=(),
    description=None,
):
    return {
        "pid": pid,
        "created": created,
        "filetime": None,
        "name": name,
        "ppid": 4,
        "cpu": cpu,
        "core_cpu": cpu * 16 if cpu is not None else None,
        "kernel": kernel,
        "mem": mem,
        "ws": ws,
        "commit": commit,
        "threads": threads,
        "handles": handles,
        "io": io,
        "read": read,
        "write": write,
        "hard": hard,
        "e": {
            "pid": pid,
            "name": name,
            "created": created,
            "exe": exe or f"C:\\Apps\\{name}",
            "cmdline": cmdline,
            "stack": tuple(stack),
            "description": description if description is not None else f"{name} worker",
        },
    }


def _cpu_packet(
    ts,
    rows,
    *,
    utility=5.0,
    busy=4.5,
    user=3.5,
    kernel=1.0,
    dpc=0.1,
    isr=0.05,
    actual_mhz=4200.0,
    queue=0.0,
    context_s=15000.0,
    calls_s=90000.0,
    irq_s=4000.0,
    dpc_s=1200.0,
    processes=None,
    threads=2000,
    handles=80000,
    ram_used=16 * GIB,
    ram_total=64 * GIB,
    standby=8 * GIB,
    modified=256 * MIB,
    free=39 * GIB,
    commit=20 * GIB,
    commit_limit=80 * GIB,
    nonpaged=512 * MIB,
    paged=768 * MIB,
    page_reads_s=1.0,
    read_bps=512 * 1024.0,
    write_bps=256 * 1024.0,
    latency_ms=0.4,
    disk_queue=0.0,
    busiest_disk="0 C:",
    active_pct=1.0,
    rx_bps=12000.0,
    tx_bps=4000.0,
    gpu=None,
    lps=None,
    logical=16,
    host="WORKSTATION-A",
    brand="AMD Ryzen 9 9950X",
    interval=1.0,
    sample_ms=8.5,
):
    if lps is None:
        lps = (
            {"group": 0, "index": 0, "label": "L3-0", "parked": False, "busy": 12.4, "actual_mhz": 4200.0},
            {"group": 0, "index": 1, "label": "L3-0", "parked": True, "busy": 0.0, "actual_mhz": 3000.0},
        )
    if gpu is None:
        gpu = {"util": 2.0, "used": 2 * GIB, "total": 24 * GIB, "temp": 38.0, "power": 24.5}
    return {
        "tab": "cpu",
        "tick_n": 1,
        "timestamp": ts,
        "sample_ms": sample_ms,
        "interval": interval,
        "source": "NtQuerySystemInformation",
        "diagnostic": "",
        "gpu": gpu,
        "system": {
            "host": host,
            "brand": brand,
            "logical": logical,
            "utility": utility,
            "busy": busy,
            "user": user,
            "kernel": kernel,
            "dpc": dpc,
            "isr": isr,
            "actual_mhz": actual_mhz,
            "queue": queue,
            "context_s": context_s,
            "calls_s": calls_s,
            "irq_s": irq_s,
            "dpc_s": dpc_s,
            "processes": processes if processes is not None else len(rows),
            "threads": threads,
            "handles": handles,
            "used": ram_used,
            "total": ram_total,
            "standby": standby,
            "modified": modified,
            "free": free,
            "commit": commit,
            "commit_limit": commit_limit,
            "nonpaged": nonpaged,
            "paged": paged,
            "page_reads_s": page_reads_s,
            "read_bps": read_bps,
            "write_bps": write_bps,
            "latency_ms": latency_ms,
            "disk_queue": disk_queue,
            "busiest_disk": busiest_disk,
            "active_pct": active_pct,
            "rx_bps": rx_bps,
            "tx_bps": tx_bps,
            "lps": lps,
        },
        "rows": rows,
    }


def _gpu_row(
    pid,
    name,
    *,
    created=2000.0,
    local=512 * MIB,
    ded=520 * MIB,
    sh=64 * MIB,
    gpu=10.0,
    eng=None,
    sm=8.0,
    cpu=2.0,
    rss=400 * MIB,
    threads=12,
    cmdline=None,
    stack=("PyTorch-CUDA", "CUDA"),
    bogus=False,
    ded_bad=False,
):
    return {
        "pid": pid,
        "local": local,
        "ded": ded,
        "sh": sh,
        "commit": ded,
        "nonlocal": 0.0,
        "bogus": bogus,
        "ded_bad": ded_bad,
        "gpu": gpu,
        "eng": eng if eng is not None else {"3D": 4.0, "Compute": 10.0, "Copy": 2.0},
        "pu": {"sm": sm, "mem": 5, "enc": 0, "dec": 0, "ts": 1} if sm is not None else None,
        "cuda": True,
        "gfx": False,
        "nvml_mem": local,
        "e": {
            "pid": pid,
            "name": name,
            "exe": f"C:\\AI\\{name}",
            "cmdline": cmdline,
            "denied": False,
            "created": created,
            "ppid": 100,
            "parent": "cmd.exe",
            "user": "operator",
            "cwd": "C:\\AI",
            "stack": list(stack),
            "cpu": cpu,
            "rss": rss,
            "threads": threads,
            "gone": False,
        },
    }


def _gpu_packet(
    ts,
    rows,
    *,
    gpu_name="NVIDIA GeForce RTX 5090",
    util_gpu=12.0,
    mem_used=4 * GIB,
    mem_total=32 * GIB,
    temp=48.0,
    power_mw=95000.0,
    ram_used=18 * GIB,
    ram_total=64 * GIB,
    cpu_percent=8.0,
    ded_sum=None,
    sh_sum=None,
    interval=1.0,
    sample_ms=11.2,
):
    if ded_sum is None:
        ded_sum = sum(r["local"] or 0 for r in rows if not r.get("bogus"))
    if sh_sum is None:
        sh_sum = sum(r["sh"] or 0 for r in rows)
    return {
        "tab": "gpu",
        "tick_n": 1,
        "timestamp": ts,
        "sample_ms": sample_ms,
        "interval": interval,
        "static": {"name": gpu_name},
        "sample": {
            "t": ts,
            "util_gpu": util_gpu,
            "mem_used": mem_used,
            "mem_total": mem_total,
            "temp": temp,
            "power": power_mw,
            "power_instant": power_mw,
        },
        "system": {
            "ram_used": ram_used,
            "ram_total": ram_total,
            "ram_percent": round(100.0 * ram_used / ram_total, 1),
            "cpu_percent": cpu_percent,
        },
        "ded_sum": ded_sum,
        "sh_sum": sh_sum,
        "rows": rows,
    }


class FlightRecorderTests(unittest.TestCase):
    def test_record_cpu_and_gpu_packets_and_schema(self):
        with FlightRecorder() as rec:
            self.assertEqual(rec.mode, "memory")
            self.assertIsNone(rec.db_path)

            # Invalid / fatal packets are cleanly ignored.
            self.assertIsNone(rec.record({"tab": "cpu", "fatal": True, "error": "boom"}))
            self.assertIsNone(rec.record({"tab": "other", "timestamp": 1000.0, "rows": []}))
            self.assertIsNone(rec.record("not-a-dict"))  # type: ignore[arg-type]

            cpu_rows = [
                _cpu_row(
                    101,
                    "python.exe",
                    cpu=14.5,
                    kernel=2.0,
                    mem=300 * MIB,
                    io=2 * MIB,
                    read=1.5 * MIB,
                    write=0.5 * MIB,
                    hard=3.0,
                    cmdline=["python.exe", "train.py", "--api-key", "demo-secret-key-1234567890"],
                    stack=("Python", "PyTorch-CUDA"),
                    description="python train.py",
                ),
            ]
            f_cpu = rec.record(_cpu_packet(1000.0, cpu_rows))
            self.assertIsNotNone(f_cpu)

            gpu_rows = [
                _gpu_row(
                    202,
                    "llama-server.exe",
                    local=8 * GIB,
                    ded=8 * GIB + 64 * MIB,
                    sh=128 * MIB,
                    gpu=34.0,
                    eng={"3D": 1.0, "Compute": 34.0, "Copy": 12.0},
                    sm=29.0,
                    cmdline=["llama-server.exe", "--model", "qwen.gguf", "--port", "8080"],
                ),
                _gpu_row(
                    203,
                    "buggy.exe",
                    created=2001.0,
                    local=999 * GIB,
                    ded=999 * GIB,
                    sh=32 * MIB,
                    gpu=0.0,
                    eng={"3D": 0.0},
                    sm=0.0,
                    bogus=True,
                ),
            ]
            f_gpu = rec.record(_gpu_packet(1001.0, gpu_rows, power_mw=245500.0))
            self.assertIsNotNone(f_gpu)

            st = rec.stats()
            self.assertEqual(st["frames"], 2)
            self.assertEqual(st["rollups"], 0)
            self.assertEqual(st["proc_meta"], 3)
            self.assertEqual(st["mode"], "memory")
            self.assertEqual(st["host"], "WORKSTATION-A")
            self.assertEqual(st["cpu_brand"], "AMD Ryzen 9 9950X")
            self.assertEqual(st["gpu_name"], "NVIDIA GeForce RTX 5090")
            self.assertEqual(st["span_seconds"], 1.0)
            self.assertEqual(st["high_res_span"], 1.0)
            self.assertGreater(st["db_bytes"], 0)

            cpu_frame = rec.get_frame(f_cpu, tier="1s")
            self.assertIsNotNone(cpu_frame)
            self.assertEqual(cpu_frame["tab"], "cpu")
            self.assertEqual(cpu_frame["sensors"]["cpu_util"], 5.0)
            self.assertEqual(cpu_frame["sensors"]["gpu_power"], 24.5)
            self.assertEqual(cpu_frame["lps"], [[0, 12, 0], [1, 0, 1]])
            self.assertEqual(len(cpu_frame["processes"]), 1)
            proc = cpu_frame["processes"][0]
            self.assertEqual(proc["pid"], 101)
            self.assertEqual(proc["stack"], ["Python", "PyTorch-CUDA"])
            self.assertIn("[redacted]", proc["cmdline"])
            self.assertNotIn("demo-secret-key-1234567890", proc["cmdline"])

            gpu_frame = rec.get_frame(f_gpu, tier="1s")
            self.assertIsNotNone(gpu_frame)
            self.assertEqual(gpu_frame["tab"], "gpu")
            self.assertAlmostEqual(gpu_frame["sensors"]["gpu_power"], 245.5, places=1)
            self.assertEqual(gpu_frame["sensors"]["gpu_compute_max"], 34.0)
            self.assertEqual(gpu_frame["sensors"]["gpu_copy_max"], 12.0)
            self.assertEqual(gpu_frame["sensors"]["gpu_3d_max"], 1.0)
            self.assertEqual(gpu_frame["sensors"]["gpu_local_sum"], 8 * GIB)
            self.assertEqual(gpu_frame["sensors"]["gpu_shared_sum"], 160 * MIB)
            self.assertIsNone(gpu_frame["lps"])
            by_pid = {p["pid"]: p for p in gpu_frame["processes"]}
            self.assertEqual(by_pid[202]["vram_local"], 8 * GIB)
            self.assertEqual(by_pid[202]["gpu_compute"], 34.0)
            self.assertEqual(by_pid[202]["gpu_sm"], 29.0)
            # Bogus row VRAM is excluded rather than corrupting telemetry.
            self.assertIsNone(by_pid[203]["vram_local"])
            self.assertIsNone(by_pid[203]["vram_ded"])
            # Mismatched tab filter returns None.
            self.assertIsNone(rec.get_frame(f_gpu, tier="1s", tab="cpu"))

    def test_keyframe_delta_reconstruction_spawn_exit_and_enrichment(self):
        with FlightRecorder() as rec:
            # Tick 0 (keyframe): 4 processes, pid 10 is pending enrichment, pid 30 will exit.
            rows0 = [
                _cpu_row(10, "idle_a.exe", created=100.0, cpu=0.0, mem=40 * MIB, exe=None, cmdline=None, stack=(), description=""),
                _cpu_row(20, "worker.exe", created=101.0, cpu=5.0, mem=200 * MIB, handles=100, threads=4),
                _cpu_row(30, "shortlived.exe", created=102.0, cpu=3.0, mem=120 * MIB, description="Short-lived build step"),
                _cpu_row(40, "no_created.exe", created=None, cpu=0.0, mem=30 * MIB),
            ]
            f0 = rec.record(_cpu_packet(2000.0, rows0))

            # Tick 1 (delta): pid 10 stays idle but gets async metadata enrichment;
            # pid 20 spikes; pid 30 exits; pid 50 spawns; pid 40 stays idle (deduplicated created_key=-1).
            rows1 = [
                _cpu_row(
                    10,
                    "idle_a.exe",
                    created=100.0,
                    cpu=0.0,
                    mem=40 * MIB,
                    exe="C:\\Tools\\idle_a.exe",
                    cmdline=["idle_a.exe", "--daemon"],
                    stack=(".NET",),
                    description="Background helper daemon",
                ),
                _cpu_row(20, "worker.exe", created=101.0, cpu=42.0, mem=250 * MIB, handles=140, threads=8),
                _cpu_row(40, "no_created.exe", created=None, cpu=0.0, mem=30 * MIB),
                _cpu_row(50, "compiler.exe", created=2001.0, cpu=18.0, mem=180 * MIB, description="Rust compiler"),
            ]
            f1 = rec.record(_cpu_packet(2001.0, rows1))

            # Verify delta compression skipped writing unchanged idle pid 10 & pid 40 into proc_samples at f1.
            f1_stored = rec._conn.execute(
                "SELECT COUNT(*) FROM proc_samples WHERE frame_id = ?", (f1,)
            ).fetchone()[0]
            # Expect only pid 20 (active/changed), pid 50 (spawned), pid 30 (exited) = 3 rows.
            self.assertEqual(f1_stored, 3)

            # Tick 2 (delta, after a 6s gap): pid 20 drops back to idle (0.0); pid 50 stays idle;
            # pid 30 is reused with a NEW created timestamp -> distinct proc_meta entry!
            rows2 = [
                _cpu_row(10, "idle_a.exe", created=100.0, cpu=0.0, mem=40 * MIB),
                _cpu_row(20, "worker.exe", created=101.0, cpu=0.0, mem=250 * MIB, handles=140, threads=8),
                _cpu_row(40, "no_created.exe", created=None, cpu=0.0, mem=30 * MIB),
                _cpu_row(50, "compiler.exe", created=2001.0, cpu=0.0, mem=180 * MIB, description="Rust compiler"),
                _cpu_row(30, "shortlived.exe", created=2007.0, cpu=1.5, mem=80 * MIB, description="Second run"),
            ]
            f2 = rec.record(_cpu_packet(2007.0, rows2))

            # Reconstruct f1: all 4 live processes present, pid 50 spawned=True, pid 30 in exited with description!
            frame1 = rec.get_frame(f1)
            self.assertEqual({p["pid"] for p in frame1["processes"]}, {10, 20, 40, 50})
            by_pid1 = {p["pid"]: p for p in frame1["processes"]}
            self.assertTrue(by_pid1[50]["spawned"])
            self.assertFalse(by_pid1[20]["spawned"])
            self.assertEqual(by_pid1[20]["cpu"], 42.0)
            self.assertEqual(by_pid1[10]["cmdline"], "idle_a.exe --daemon")
            self.assertEqual(by_pid1[10]["stack"], [".NET"])
            self.assertEqual(len(frame1["exited"]), 1)
            ex = frame1["exited"][0]
            self.assertEqual(ex["pid"], 30)
            self.assertTrue(ex["exited"])
            self.assertEqual(ex["name"], "shortlived.exe")
            self.assertEqual(ex["description"], "Short-lived build step")
            self.assertEqual(ex["mem"], 120 * MIB)

            # Reconstruct f2: gap_before recorded, pid 20 dropped cleanly back to 0.0,
            # pid 50 is no longer marked spawned, old pid 30 is gone, new pid 30 is spawned.
            frame2 = rec.get_frame(f2)
            self.assertEqual(frame2["gap_before"], 6.0)
            self.assertEqual(frame2["exited"], [])
            by_pid2 = {p["pid"]: p for p in frame2["processes"]}
            self.assertEqual(by_pid2[20]["cpu"], 0.0)
            self.assertFalse(by_pid2[50]["spawned"])
            self.assertTrue(by_pid2[30]["spawned"])
            self.assertEqual(by_pid2[30]["created"], 2007.0)
            self.assertNotEqual(by_pid2[30]["proc_id"], ex["proc_id"])

            # Verify periodic keyframe cadence (every KEYFRAME_INTERVAL ticks).
            last_fid = f2
            for step in range(3, KEYFRAME_INTERVAL + 2):
                last_fid = rec.record(_cpu_packet(2007.0 + step, rows2))
            kf_rows = rec._conn.execute(
                "SELECT frame_id, is_keyframe FROM frames ORDER BY frame_id ASC"
            ).fetchall()
            self.assertEqual(kf_rows[0][1], 1)
            self.assertEqual(kf_rows[1][1], 0)
            self.assertEqual(kf_rows[KEYFRAME_INTERVAL][1], 1)
            self.assertIsNotNone(rec.get_frame(last_fid))

    def test_spike_detection_and_zero_false_positives(self):
        with FlightRecorder() as rec:
            # 5 flat idle CPU ticks -> zero spikes.
            base_rows = [_cpu_row(1, "idle.exe", cpu=0.0)]
            for i in range(5):
                rec.record(_cpu_packet(3000.0 + i, base_rows))
            self.assertEqual(rec.find_spikes(tab="cpu"), [])
            self.assertEqual(rec.stats()["spikes_count"], 0)

            # CPU spike (delta +30 and absolute >= 85)
            f_cpu = rec.record(_cpu_packet(3005.0, base_rows, utility=91.0, busy=88.0))
            fr = rec.get_frame(f_cpu)
            self.assertGreaterEqual(fr["spike_score"], 1.0)
            self.assertIn("CPU", fr["spike_tags"])

            # Return to calm baseline
            rec.record(_cpu_packet(3006.0, base_rows))

            # READYQ spike (logical=16 -> threshold=8)
            f_rq = rec.record(_cpu_packet(3007.0, base_rows, queue=10.0))
            self.assertIn("READYQ", rec.get_frame(f_rq)["spike_tags"])

            # DISK latency spike
            f_disk_lat = rec.record(_cpu_packet(3008.0, base_rows, latency_ms=38.0))
            self.assertIn("DISK", rec.get_frame(f_disk_lat)["spike_tags"])

            # DISK throughput spike (>= 250 MiB/s)
            f_disk_io = rec.record(_cpu_packet(3009.0, base_rows, read_bps=200 * MIB, write_bps=120 * MIB))
            self.assertIn("DISK", rec.get_frame(f_disk_io)["spike_tags"])

            # FAULTS spike
            f_faults = rec.record(_cpu_packet(3010.0, base_rows, page_reads_s=350.0))
            self.assertIn("FAULTS", rec.get_frame(f_faults)["spike_tags"])

            # RAM jump (+768 MiB)
            f_ram = rec.record(_cpu_packet(3011.0, base_rows, ram_used=16 * GIB + 768 * MIB))
            self.assertIn("RAM", rec.get_frame(f_ram)["spike_tags"])

            # Switch to GPU tab: 4 flat idle ticks -> zero GPU spikes.
            gpu_rows = [_gpu_row(10, "desktop.exe", local=512 * MIB, gpu=2.0, eng={"3D": 2.0, "Copy": 1.0})]
            for i in range(4):
                rec.record(_gpu_packet(3020.0 + i, gpu_rows, util_gpu=3.0, mem_used=2 * GIB, mem_total=24 * GIB))
            self.assertEqual(rec.find_spikes(tab="gpu"), [])

            # VRAM jump (+512 MiB) + GPU util jump (+55%) + Copy engine spike (75%)
            hot_gpu_rows = [_gpu_row(10, "desktop.exe", local=1 * GIB, gpu=60.0, eng={"3D": 58.0, "Copy": 75.0})]
            f_gpu_hot = rec.record(
                _gpu_packet(3024.0, hot_gpu_rows, util_gpu=58.0, mem_used=2 * GIB + 512 * MIB, mem_total=24 * GIB)
            )
            gfr = rec.get_frame(f_gpu_hot)
            self.assertIn("VRAM", gfr["spike_tags"])
            self.assertIn("GPU", gfr["spike_tags"])
            self.assertGreaterEqual(gfr["spike_score"], 2.0)

    def test_two_tier_rollup_compaction_orphan_prune_and_size_cap(self):
        with FlightRecorder(
            high_res_seconds=30,
            rollup_seconds=120,
            rollup_bucket_seconds=10,
        ) as rec:
            # 35 persistent processes + 1 ephemeral process only alive in the first 5 ticks.
            steady = [_cpu_row(100 + i, f"svc_{i}.exe", created=500.0 + i, cpu=0.0, mem=(40 + i) * MIB) for i in range(35)]
            for t in range(50):
                ts = 1000.0 + t
                rows = list(steady)
                if t < 5:
                    rows.append(_cpu_row(9999, "ephemeral.exe", created=1000.0, cpu=30.0, mem=200 * MIB))
                is_spike_tick = t == 5
                rec.record(
                    _cpu_packet(
                        ts,
                        rows,
                        utility=92.0 if is_spike_tick else 6.0,
                        busy=90.0 if is_spike_tick else 5.0,
                    )
                )

            rec.maintenance(now_ts=1049.0)
            st = rec.stats()
            # Cutoff = 1049 - 30 = 1019 -> frames 1000..1018 rolled into buckets 1000 and 1010; 1019..1049 stay in 1s.
            self.assertEqual(st["frames"], 31)
            self.assertEqual(st["rollups"], 2)
            self.assertGreaterEqual(st["spikes_count"], 1)

            # Earliest surviving 1s frame (1019.0) must be promoted to keyframe so reconstruction is lossless.
            first_hr_row = rec._conn.execute(
                "SELECT frame_id, ts, is_keyframe FROM frames ORDER BY frame_id ASC LIMIT 1"
            ).fetchone()
            self.assertEqual(first_hr_row[1], 1019.0)
            self.assertEqual(first_hr_row[2], 1)
            first_hr_frame = rec.get_frame(first_hr_row[0], tier="1s")
            self.assertEqual(len(first_hr_frame["processes"]), 35)

            # Top-25 process cap enforced in rollup_procs.
            for b_ts in (1000, 1010):
                cnt = rec._conn.execute(
                    "SELECT COUNT(*) FROM rollup_procs WHERE bucket_ts = ? AND tab = 'cpu'", (b_ts,)
                ).fetchone()[0]
                self.assertLessEqual(cnt, 25)
                self.assertGreater(cnt, 0)

            # Rollup frame reconstruction preserves the spike at t=1005 in bucket 1000.
            rollup_frame = rec.get_frame(1000, tier="10s", tab="cpu")
            self.assertIsNotNone(rollup_frame)
            self.assertEqual(rollup_frame["tier"], "10s")
            self.assertIn("CPU", rollup_frame["spike_tags"])
            self.assertGreaterEqual(rollup_frame["sensors"]["cpu_util"], 90.0)
            self.assertIn(9999, {p["pid"] for p in rollup_frame["processes"]})
            # Quiet bucket 1010 carries forward steady baseline processes (top 25) and excludes exited pid 9999.
            rollup_frame2 = rec.get_frame(1010, tier="10s", tab="cpu")
            self.assertIsNotNone(rollup_frame2)
            self.assertEqual(len(rollup_frame2["processes"]), 25)
            self.assertNotIn(9999, {p["pid"] for p in rollup_frame2["processes"]})

            # timeline(zoom="high_res") vs timeline(zoom="all") has zero overlap and chronological order.
            tl_hr = rec.timeline(zoom="high_res")
            tl_all = rec.timeline(zoom="all")
            self.assertEqual(len(tl_hr), 31)
            self.assertEqual(len(tl_all), 33)
            self.assertEqual([e["tier"] for e in tl_all[:2]], ["10s", "10s"])
            self.assertTrue(all(e["tier"] == "1s" for e in tl_all[2:]))
            self.assertLess(tl_all[1]["ts"], tl_all[2]["ts"])
            self.assertEqual(tl_all, sorted(tl_all, key=lambda e: e["ts"]))

            # Advance time past rollup expiry -> rollups and ephemeral orphan proc_meta pruned.
            rec.maintenance(now_ts=1200.0)
            self.assertEqual(rec.stats()["rollups"], 0)
            self.assertEqual(rec.stats()["frames"], 0)
            self.assertEqual(rec.stats()["proc_meta"], 0)

        # Hard max_db_bytes ceiling enforcement test on disk WAL DB.
        with tempfile.TemporaryDirectory() as tmpdir:
            cap = 112 * 1024
            db_path = Path(tmpdir) / "capped.sqlite"
            with FlightRecorder(db_path, high_res_seconds=3600, max_db_bytes=cap) as rec:
                for t in range(120):
                    # Create changing processes so DB grows well past cap.
                    rows = [
                        _cpu_row(
                            500 + (t * 7 + i) % 250,
                            f"churn_{i}.exe",
                            created=float(t * 100 + i),
                            cpu=float((i % 15) + 1),
                            mem=(60 + t) * MIB,
                            cmdline=[f"churn_{i}.exe", "--payload", "x" * 200],
                        )
                        for i in range(15)
                    ]
                    rec.record(_cpu_packet(5000.0 + t, rows))
                rec.maintenance(now_ts=5119.0)
                st = rec.stats()
                self.assertLessEqual(st["db_bytes"], cap)
                self.assertGreater(st["frames"], 0)
                tl = rec.timeline(zoom="high_res")
                self.assertIsNotNone(rec.get_frame(tl[0]["id"]))
                self.assertIsNotNone(rec.get_frame(tl[-1]["id"]))

    def test_timeline_find_spikes_diff_frames_and_find_baseline(self):
        with FlightRecorder() as rec:
            for t in range(12):
                rows = [
                    _cpu_row(10, "steady.exe", created=10.0, cpu=1.0, mem=100 * MIB, handles=50, threads=2),
                    _cpu_row(20, "spiker.exe", created=20.0, cpu=2.0, mem=200 * MIB, handles=100, threads=4, io=1000.0),
                    _cpu_row(30, "leaver.exe", created=30.0, cpu=4.0, mem=150 * MIB, description="Job finishing"),
                ]
                rec.record(_cpu_packet(6000.0 + t, rows, utility=8.0, ram_used=16 * GIB))

            # Tick 12: spike! spiker jumps +45% CPU and +300 MiB RAM; newcomer spawns; leaver exits; steady unchanged.
            spike_rows = [
                _cpu_row(10, "steady.exe", created=10.0, cpu=1.0, mem=100 * MIB, handles=50, threads=2),
                _cpu_row(20, "spiker.exe", created=20.0, cpu=47.0, mem=500 * MIB, handles=220, threads=12, io=40 * MIB),
                _cpu_row(40, "newcomer.exe", created=6012.0, cpu=22.0, mem=256 * MIB, description="Fresh compile"),
            ]
            rec.record(_cpu_packet(6012.0, spike_rows, utility=88.0, ram_used=16 * GIB + 600 * MIB))

            # Add one GPU frame at the end to test same-tab baseline preference.
            rec.record(_gpu_packet(6013.0, [_gpu_row(99, "render.exe")]))

            tl = rec.timeline(zoom="all")
            spikes = rec.find_spikes(zoom="all")
            self.assertEqual(spikes, [12])

            base_entry = find_baseline_entry(tl, 12, window_seconds=10.0)
            self.assertIsNotNone(base_entry)
            self.assertEqual(base_entry["ts"], 6002.0)
            self.assertEqual(base_entry["tab"], "cpu")

            # Early index falls back to earliest available entry.
            early_base = FlightRecorder.find_baseline_entry(tl, 3, window_seconds=10.0)
            self.assertEqual(early_base["ts"], 6000.0)
            self.assertIsNone(find_baseline_entry(tl, 0, window_seconds=10.0))

            # First GPU frame must NOT fall back across tabs to a prior CPU entry.
            gpu_base = find_baseline_entry(tl, 13, window_seconds=10.0)
            self.assertIsNone(gpu_base)

            before_frame = rec.get_frame(base_entry["id"], tier=base_entry["tier"])
            after_frame = rec.get_frame(tl[12]["id"], tier=tl[12]["tier"])
            gpu_frame = rec.get_frame(tl[13]["id"], tier=tl[13]["tier"])
            diff = diff_frames(before_frame, after_frame, limit=12)
            # Also callable as method on FlightRecorder.
            self.assertEqual(diff, rec.diff_frames(before_frame, after_frame, limit=12))
            self.assertFalse(diff["tab_mismatch"])

            # Cross-tab diff refuses to poison process/sensor deltas.
            cross = diff_frames(after_frame, gpu_frame)
            self.assertTrue(cross["tab_mismatch"])
            self.assertEqual(cross["changes"], [])
            self.assertEqual(cross["sensors"], {})
            self.assertEqual(cross["spawned_count"], 0)
            self.assertEqual(cross["exited_count"], 0)

            self.assertEqual(diff["dt"], 10.0)
            self.assertEqual(diff["sensors"]["cpu_util"]["delta"], 80.0)
            self.assertEqual(diff["sensors"]["ram_used"]["delta"], 600 * MIB)
            self.assertEqual(diff["spawned_count"], 1)
            self.assertEqual(diff["exited_count"], 1)

            changes_by_pid = {c["pid"]: c for c in diff["changes"]}
            self.assertNotIn(10, changes_by_pid)  # Unchanged steady process excluded.
            self.assertEqual(changes_by_pid[20]["status"], "changed")
            self.assertEqual(changes_by_pid[20]["d_cpu"], 45.0)
            self.assertEqual(changes_by_pid[20]["d_mem"], 300 * MIB)
            self.assertEqual(changes_by_pid[20]["d_handles"], 120)
            self.assertEqual(changes_by_pid[20]["d_threads"], 8)
            self.assertEqual(changes_by_pid[40]["status"], "spawned")
            self.assertEqual(changes_by_pid[40]["d_cpu"], 22.0)
            self.assertEqual(changes_by_pid[30]["status"], "exited")
            self.assertEqual(changes_by_pid[30]["d_mem"], -150 * MIB)
            self.assertEqual(changes_by_pid[30]["description"], "Job finishing")
            # spiker has the highest composite score and ranks #1.
            self.assertEqual(diff["changes"][0]["pid"], 20)

            # None frames handled cleanly.
            half_diff = diff_frames(None, after_frame)
            self.assertIsNone(half_diff["dt"])
            self.assertEqual(half_diff["changes"], [])
            empty_diff = diff_frames(None, None)
            self.assertEqual(empty_diff["changes"], [])

    def test_export_clip_full_and_windowed_and_open_readonly(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            with FlightRecorder(high_res_seconds=40, rollup_seconds=300, rollup_bucket_seconds=10) as rec:
                steady_rows = [
                    _cpu_row(1, "anchor_idle.exe", created=10.0, cpu=0.0, mem=90 * MIB, description="Anchor daemon"),
                    _cpu_row(2, "active.exe", created=11.0, cpu=5.0, mem=120 * MIB, description="Main worker"),
                ]
                for t in range(50):
                    rows = list(steady_rows)
                    rows[1] = _cpu_row(2, "active.exe", created=11.0, cpu=5.0 + (t % 10), mem=120 * MIB, description="Main worker")
                    if t == 5:
                        rows.append(_cpu_row(77, "old_only.exe", created=7005.0, cpu=25.0, mem=80 * MIB))
                    rec.record(_cpu_packet(7000.0 + t, rows))
                rec.maintenance(now_ts=7049.0)

                # Full export
                full_path = tmp / "full.sqlite"
                full_info = rec.export_clip(full_path)
                self.assertEqual(full_info["frames"], rec.stats()["frames"])
                self.assertEqual(full_info["rollups"], rec.stats()["rollups"])
                self.assertGreater(full_info["bytes"], 0)
                self.assertFalse(Path(str(full_path) + "-wal").exists())

                with FlightRecorder.open_readonly(full_path) as clip:
                    self.assertEqual(clip.mode, "clip")
                    self.assertEqual(clip.stats()["frames"], full_info["frames"])
                    self.assertEqual(clip.stats()["rollups"], full_info["rollups"])
                    self.assertIsNone(clip.record(_cpu_packet(8000.0, steady_rows)))
                    clip.maintenance(now_ts=99999.0)  # no-op in readonly mode
                    self.assertEqual(clip.stats()["frames"], full_info["frames"])

                # Windowed export landing mid-delta (last 10 seconds: t=7039..7049)
                win_path = tmp / "window10s.sqlite"
                win_info = rec.export_clip(win_path, since_seconds=10)
                self.assertEqual(win_info["frames"], 11)
                self.assertEqual(win_info["rollups"], 0)

                with FlightRecorder.open_readonly(win_path) as wclip:
                    tl = wclip.timeline(zoom="all")
                    self.assertEqual(len(tl), 11)
                    # First exported frame must reconstruct unchanged idle anchor_idle.exe carried from earlier keyframe!
                    first_fr = wclip.get_frame(tl[0]["id"])
                    self.assertEqual({p["pid"] for p in first_fr["processes"]}, {1, 2})
                    # Unreferenced old_only.exe proc_meta was not copied into the trailing window clip.
                    self.assertEqual(wclip.stats()["proc_meta"], 2)

            # Invalid clip handling
            with self.assertRaises(ValueError):
                FlightRecorder.open_readonly(tmp / "does_not_exist.sqlite")

            corrupt_path = tmp / "corrupt.sqlite"
            corrupt_path.write_bytes(b"not a valid sqlite database at all")
            with self.assertRaises(ValueError):
                FlightRecorder.open_readonly(corrupt_path)

            wrong_ver_path = tmp / "wrong_ver.sqlite"
            conn = sqlite3.connect(str(wrong_ver_path))
            try:
                conn.executescript(hist._SCHEMA_SQL)
                conn.execute("INSERT INTO meta(key, value) VALUES ('schema_version', 'flight-recorder/999')")
                conn.commit()
            finally:
                conn.close()
            with self.assertRaises(ValueError):
                FlightRecorder.open_readonly(wrong_ver_path)

            with self.assertRaises(ValueError):
                FlightRecorder(None, readonly=True)

    def test_wal_persistence_reopen_and_crash_survival(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "nested" / "live.sqlite"
            rows_a = [
                _cpu_row(100, "stay.exe", created=10.0, cpu=1.0, mem=100 * MIB),
                _cpu_row(200, "gone_after_restart.exe", created=20.0, cpu=5.0, mem=80 * MIB, description="Pre-restart worker"),
            ]
            with FlightRecorder(db_path) as rec:
                self.assertEqual(rec.mode, "wal")
                for t in range(5):
                    rec.record(_cpu_packet(8000.0 + t, rows_a))
                # Exporting onto the active open DB path must fail cleanly.
                with self.assertRaises(ValueError):
                    rec.export_clip(db_path)

            # Reopen WAL DB cleanly and continue recording after a 12s downtime gap.
            rows_b = [_cpu_row(100, "stay.exe", created=10.0, cpu=2.0, mem=100 * MIB)]
            with FlightRecorder(db_path) as rec:
                self.assertEqual(rec.stats()["frames"], 5)
                f_after = rec.record(_cpu_packet(8016.0, rows_b))
                fr = rec.get_frame(f_after)
                self.assertEqual(fr["gap_before"], 12.0)
                # First frame after reopen is a keyframe and detects process that exited while down.
                is_kf = rec._conn.execute("SELECT is_keyframe FROM frames WHERE frame_id = ?", (f_after,)).fetchone()[0]
                self.assertEqual(is_kf, 1)
                self.assertEqual([p["pid"] for p in fr["exited"]], [200])
                self.assertEqual(fr["exited"][0]["description"], "Pre-restart worker")

            # Simulated crash: uncheckpointed WAL file (close raw connection without checkpoint).
            crash_path = Path(tmpdir) / "crash.sqlite"
            rec_crash = FlightRecorder(crash_path)
            for t in range(6):
                rec_crash.record(_cpu_packet(9000.0 + t, rows_b))
            # Bypass rec_crash.close() checkpoint to simulate sudden process death with live WAL.
            rec_crash._closed = True
            rec_crash._conn.close()

            with FlightRecorder.open_readonly(crash_path) as ro:
                self.assertEqual(ro.stats()["frames"], 6)
            with FlightRecorder(crash_path) as rw:
                self.assertEqual(rw.stats()["frames"], 6)
                rw.record(_cpu_packet(9006.0, rows_b))
                self.assertEqual(rw.stats()["frames"], 7)

        # default_record_path helper
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": r"C:\Users\Test\AppData\Local"}, clear=False):
            p = default_record_path()
            self.assertEqual(p, Path(r"C:\Users\Test\AppData\Local") / "gpuwatch" / "flight-recorder.sqlite")
        with mock.patch.dict(os.environ, {"LOCALAPPDATA": ""}, clear=False):
            p = default_record_path()
            self.assertEqual(p.name, "flight-recorder.sqlite")
            self.assertEqual(p.parent.name, "gpuwatch")

    def test_thread_safety_concurrent_record_and_read(self):
        with FlightRecorder() as rec:
            errors = []
            stop = threading.Event()

            def writer():
                try:
                    for i in range(40):
                        rows = [_cpu_row(10 + j, f"p{j}.exe", created=1.0 + j, cpu=float(i % 10)) for j in range(10)]
                        rec.record(_cpu_packet(10000.0 + i, rows))
                except Exception as exc:
                    errors.append(exc)
                finally:
                    stop.set()

            def reader():
                try:
                    while not stop.is_set():
                        tl = rec.timeline(zoom="all")
                        if tl:
                            rec.get_frame(tl[-1]["id"], tier=tl[-1]["tier"])
                        rec.stats()
                except Exception as exc:
                    errors.append(exc)

            t_w = threading.Thread(target=writer)
            t_r = threading.Thread(target=reader)
            t_w.start()
            t_r.start()
            t_w.join(timeout=10.0)
            t_r.join(timeout=10.0)
            self.assertEqual(errors, [])
            self.assertEqual(rec.stats()["frames"], 40)

    def test_performance_microbenchmark_60_ticks_150_procs(self):
        with FlightRecorder() as rec:
            # Build 150 synthetic processes: 130 steady/idle, 20 changing every tick.
            base_procs = [
                _cpu_row(
                    1000 + i,
                    f"proc_{i:03d}.exe",
                    created=500.0 + i,
                    cpu=0.0,
                    mem=(20 + (i % 60)) * MIB,
                    handles=80 + i,
                    threads=4,
                    io=0.0,
                )
                for i in range(150)
            ]
            packets = []
            for tick in range(60):
                rows = list(base_procs)
                for j in range(20):
                    idx = j * 3
                    rows[idx] = _cpu_row(
                        1000 + idx,
                        f"proc_{idx:03d}.exe",
                        created=500.0 + idx,
                        cpu=round(1.5 + ((tick + j) % 15) * 0.7, 2),
                        mem=(80 + tick) * MIB,
                        handles=150 + tick,
                        threads=6,
                        io=float(64 * 1024 * ((tick + j) % 10 + 1)),
                    )
                packets.append(_cpu_packet(20000.0 + tick, rows, utility=18.0 + (tick % 10)))

            t0 = time.perf_counter()
            fids = [rec.record(pkt) for pkt in packets]
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            per_tick_ms = elapsed_ms / len(packets)

            st = rec.stats()
            self.assertEqual(st["frames"], 60)
            # 60 ticks with 150 processes must stay fast and compact (< 1 MiB in SQLite).
            self.assertLess(per_tick_ms, 15.0, f"Recording too slow: {per_tick_ms:.2f} ms/tick")
            self.assertLess(st["db_bytes"], 1024 * 1024, f"DB too large: {st['db_bytes']} bytes")

            # Spot-check mid-delta reconstruction at tick 45.
            fr45 = rec.get_frame(fids[45])
            self.assertIsNotNone(fr45)
            self.assertEqual(len(fr45["processes"]), 80)  # Top-80 keyframe cap enforced.
            by_pid = {p["pid"]: p for p in fr45["processes"]}
            self.assertAlmostEqual(by_pid[1000]["cpu"], round(1.5 + (45 % 15) * 0.7, 2), places=2)

    def test_keyframe_and_tier_boundary_no_phantom_spawns_or_exits(self):
        with FlightRecorder(high_res_seconds=35, rollup_seconds=300, rollup_bucket_seconds=10) as rec:
            # 140 long-running pre-existing processes (created hours earlier).
            def make_rows(tick, *, wakeup_pid=None, drop_pid=None, spawn_pid=None):
                rows = []
                for i in range(140):
                    pid = 2000 + i
                    if pid == drop_pid:
                        continue
                    # Keep i in 0..59 steady; at tick 30 boost idle procs i in 80..99 so they enter top-80
                    # and displace i in 60..79 without changing the overlapping 0..59 processes.
                    if tick >= 30 and 80 <= i < 100:
                        mem_mib = 180
                    else:
                        mem_mib = 200 - i
                    cpu = 0.0
                    io = 0.0
                    if pid == wakeup_pid:
                        cpu = 35.0
                        io = 12.0 * MIB
                    rows.append(
                        _cpu_row(
                            pid,
                            f"svc_{i:03d}.exe",
                            created=1000.0 + i,
                            cpu=cpu,
                            mem=mem_mib * MIB,
                            handles=700 + i,
                            threads=8,
                            io=io,
                        )
                    )
                if spawn_pid is not None:
                    rows.append(
                        _cpu_row(
                            spawn_pid,
                            "fresh_spawn.exe",
                            created=30000.0 + tick,
                            cpu=12.0,
                            mem=64 * MIB,
                            handles=90,
                            threads=4,
                        )
                    )
                return rows

            fids = []
            for tick in range(32):
                # pid 2005 truly exits at tick 25; pid 2135 (outside top-80) wakes up at tick 30.
                drop = 2005 if tick >= 25 else None
                wakeup = 2135 if tick >= 30 else None
                spawn = 9500 if tick >= 31 else None
                fids.append(rec.record(_cpu_packet(30000.0 + tick, make_rows(tick, wakeup_pid=wakeup, drop_pid=drop, spawn_pid=spawn))))

            # Diff across the tick-30 keyframe boundary (tick 20 -> tick 30):
            # ~20 idle pre-existing processes swapped in/out of top-80, pid 2135 woke up, pid 2005 exited at tick 25.
            f_before = rec.get_frame(fids[20], tier="1s")
            f_after = rec.get_frame(fids[30], tier="1s")
            exited_ids = rec.exited_between(fids[20], fids[30], "cpu")
            self.assertEqual(len(exited_ids), 1)

            diff_with_ids = diff_frames(f_before, f_after, limit=50, exited_ids=exited_ids)
            self.assertEqual(diff_with_ids["spawned_count"], 0)
            self.assertEqual(diff_with_ids["exited_count"], 1)
            by_pid = {c["pid"]: c for c in diff_with_ids["changes"]}
            # Woken pre-existing process gets honest CPU/IO deltas and NO hallucinated RAM/handle delta!
            self.assertIn(2135, by_pid)
            self.assertEqual(by_pid[2135]["status"], "changed")
            self.assertEqual(by_pid[2135]["d_cpu"], 35.0)
            self.assertEqual(by_pid[2135]["d_io"], 12.0 * MIB)
            self.assertIsNone(by_pid[2135]["d_mem"])
            self.assertIsNone(by_pid[2135]["d_handles"])
            self.assertIsNone(by_pid[2135]["d_threads"])
            self.assertIsNone(by_pid[2135]["d_vram"])
            # Truly exited pid 2005 is reported as exited; none of the ~20 rank-evicted idle procs are!
            self.assertIn(2005, by_pid)
            self.assertEqual(by_pid[2005]["status"], "exited")
            # Idle pre-existing processes entering top-80 produce ZERO noise!
            self.assertEqual(len(diff_with_ids["changes"]), 2)

            # Even without exited_ids, capped top-80 keyframe never fabricates ~20 fake exits!
            diff_no_ids = diff_frames(f_before, f_after, limit=50)
            self.assertEqual(diff_no_ids["spawned_count"], 0)
            self.assertEqual(diff_no_ids["exited_count"], 0)

            # Tick 31 has a genuine new spawn (created=30031.0 > before_ts - 1.5).
            f_after_spawn = rec.get_frame(fids[31], tier="1s")
            diff_spawn = diff_frames(f_before, f_after_spawn, limit=50, exited_ids=rec.exited_between(fids[20], fids[31], "cpu"))
            self.assertEqual(diff_spawn["spawned_count"], 1)
            self.assertEqual({c["pid"] for c in diff_spawn["changes"] if c["status"] == "spawned"}, {9500})

            # Cross-tier (10s top-25 -> 1s top-80) boundary never derives spawns/exits from top-K set difference.
            rec.maintenance(now_ts=30045.0)
            rollup_f = rec.get_frame(30000, tier="10s", tab="cpu")
            self.assertIsNotNone(rollup_f)
            tier_diff = diff_frames(rollup_f, f_after_spawn, limit=50)
            self.assertEqual(tier_diff["spawned_count"], 1)  # Only genuine spawn 9500!
            self.assertEqual(tier_diff["exited_count"], 0)

    def test_regex_redaction_skipped_on_steady_cached_ticks(self):
        with FlightRecorder() as rec:
            rows = [
                _cpu_row(
                    300 + i,
                    f"worker_{i}.exe",
                    created=100.0 + i,
                    cpu=2.0 if i < 20 else 0.0,
                    mem=(50 + i) * MIB,
                    cmdline=[f"worker_{i}.exe", "--token", "secret123456"],
                    description=f"worker {i} running",
                )
                for i in range(150)
            ]
            # Tick 0 populates cache for top 80 processes.
            rec.record(_cpu_packet(40000.0, rows))

            # Subsequent 10 steady ticks must invoke _redact ZERO times!
            with mock.patch("gpuwatch_history._redact", wraps=hist._redact) as spy:
                for t in range(1, 11):
                    # Mutate numeric CPU on active rows while keeping metadata unchanged.
                    tick_rows = [dict(r, cpu=(2.0 + (t % 5)) if idx < 20 else 0.0) for idx, r in enumerate(rows)]
                    rec.record(_cpu_packet(40000.0 + t, tick_rows))
                self.assertEqual(spy.call_count, 0)

    def test_stats_cache_post_close_guards_and_unrelated_sqlite_untouched(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)

            # 1. Unrelated SQLite file must NOT be mutated to WAL when rejected.
            unrelated = tmp / "other_app.sqlite"
            conn = sqlite3.connect(str(unrelated))
            try:
                conn.execute("PRAGMA journal_mode=DELETE")
                conn.execute("CREATE TABLE notes (id INTEGER PRIMARY KEY, body TEXT)")
                conn.execute("INSERT INTO notes (body) VALUES ('hello')")
                conn.commit()
            finally:
                conn.close()
            before_bytes = unrelated.read_bytes()

            with self.assertRaises(ValueError):
                FlightRecorder(unrelated)

            self.assertEqual(unrelated.read_bytes(), before_bytes)
            self.assertFalse(Path(str(unrelated) + "-wal").exists())
            self.assertFalse(Path(str(unrelated) + "-shm").exists())

            # 2. stats() caching (0 SQLite queries on hit) and invalidation on record()/maintenance().
            rec = FlightRecorder()
            rec.record(_cpu_packet(50000.0, [_cpu_row(1, "a.exe", cpu=1.0)]))
            with mock.patch.object(rec, "_compute_stats", wraps=rec._compute_stats) as spy:
                s1 = rec.stats()
                s2 = rec.stats()
                self.assertEqual(s1, s2)
                self.assertEqual(spy.call_count, 1)
                # Mutating returned dict does not corrupt cache.
                s1["frames"] = 999
                self.assertEqual(rec.stats()["frames"], 1)
                self.assertEqual(spy.call_count, 1)

                # record() invalidates cache.
                rec.record(_cpu_packet(50001.0, [_cpu_row(1, "a.exe", cpu=2.0)]))
                self.assertEqual(rec.stats()["frames"], 2)
                self.assertEqual(spy.call_count, 2)

                # maintenance() invalidates cache.
                rec.maintenance(now_ts=50001.0)
                rec.stats()
                self.assertEqual(spy.call_count, 3)

            # 3. Export clip -> readonly clip pre-computes stats() cache on open (0 queries later).
            clip_path = tmp / "cached_clip.sqlite"
            rec.export_clip(clip_path)
            with FlightRecorder.open_readonly(clip_path) as clip:
                with mock.patch.object(clip, "_compute_stats", wraps=clip._compute_stats) as clip_spy:
                    self.assertEqual(clip.stats()["frames"], 2)
                    self.assertEqual(clip.stats()["frames"], 2)
                    self.assertEqual(clip_spy.call_count, 0)

            # 4. Post-close guards prevent raw sqlite3.ProgrammingError on every public method.
            rec.close()
            self.assertIsNone(rec.record(_cpu_packet(50002.0, [])))
            rec.maintenance(now_ts=50002.0)
            self.assertEqual(rec.stats()["frames"], 2)  # returns last cached stats cleanly
            self.assertEqual(rec.timeline(), [])
            self.assertEqual(rec.find_spikes(), [])
            self.assertIsNone(rec.get_frame(1))
            self.assertEqual(rec.exited_between(1, 2, "cpu"), set())
            with self.assertRaises(RuntimeError):
                rec.export_clip(tmp / "after_close.sqlite")


if __name__ == "__main__":
    unittest.main()
