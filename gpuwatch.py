#!/usr/bin/env python3
"""
gpuwatch - live Windows CPU and NVIDIA GPU monitoring with per-process attribution.

Sources
  NVML (nvml.dll)            device sensors: temps, fans, clocks, power, utilisation, PCIe, memory, CUDA process list
  PDH perf counters          per-process Dedicated/Shared GPU memory and per-engine utilisation (what Task Manager uses)
  D3DKMT (gdi32)             maps the perf-counter adapter LUID to the NVIDIA PCI bus so other adapters are excluded
  NVAPI (nvapi64.dll)        fan RPM, core voltage, bus/video utilisation, extra thermal channels (best effort)
  psutil                     process names, command lines, parent, CPU, RAM, loaded DLLs -> AI stack hints
  Ollama / LM Studio APIs    which models are loaded right now

Keys: 1 GPUWatch  2 CPUWatch  Tab switch  q quit  s sort  a show all rows  c detail (summary, cwd, parent)  d all-sensors page  p pause  +/- interval
"""
import sys, os, re, time, json, ctypes, ctypes.wintypes as wt, threading, warnings, argparse, datetime
import math
from pathlib import Path
from types import SimpleNamespace
import urllib.request
from ctypes import (c_uint, c_int, c_void_p, c_ulong, c_double, c_longlong, c_long, c_size_t, c_int32, c_uint32,
                    POINTER, byref, Structure, Union, cast, create_string_buffer, memmove, addressof, sizeof)

import psutil
try:
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="The pynvml package is deprecated", category=FutureWarning)
        import pynvml as nv
except (ImportError, OSError):
    nv = None

import cpuwatch
import cpuwatch_render
import gpuwatch_history
import gpuwatch_replay_render
from gpuwatch_runtime import DashboardCoordinator, View, make_state
from gpuwatch_shared import (MiB, hb, hb_short, mib, pct, temp_style, pct_style, dur, kv_lines,
                             _glyphs, FULL, EMPTY, bar, STACK_HINTS, KNOWN, _arg, _chromium_role,
                             _llama_args, describe)
from rich.console import Console, Group
from rich.table import Table
from rich.panel import Panel
from rich.text import Text
from rich.style import Style
from rich.live import Live
from rich import box

APP = "gpuwatch"
VER = "2.0"
NCPU = psutil.cpu_count() or 1


def _try(fn, *a, default=None):
    try:
        return fn(*a)
    except Exception:
        return default


def enable_console_vt():
    """Enable cursor/alternate-screen escapes for an attached Windows console."""
    if os.name != "nt" or not _try(lambda: sys.stdout.isatty(), default=False):
        return False
    try:
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetStdHandle.argtypes = [wt.DWORD]
        kernel.GetStdHandle.restype = wt.HANDLE
        kernel.GetConsoleMode.argtypes = [wt.HANDLE, POINTER(wt.DWORD)]
        kernel.GetConsoleMode.restype = wt.BOOL
        kernel.SetConsoleMode.argtypes = [wt.HANDLE, wt.DWORD]
        kernel.SetConsoleMode.restype = wt.BOOL
        handle = kernel.GetStdHandle(-11)  # STD_OUTPUT_HANDLE; HANDLE is pointer-sized.
        if handle in (None, 0, c_void_p(-1).value):
            return False
        mode = wt.DWORD()
        if not kernel.GetConsoleMode(handle, byref(mode)):
            return False  # Files and pipes do not have a console mode.
        wanted = mode.value | 0x0001 | 0x0004  # PROCESSED_OUTPUT | VIRTUAL_TERMINAL_PROCESSING
        return wanted == mode.value or bool(kernel.SetConsoleMode(handle, wanted))
    except (AttributeError, OSError, ValueError):
        return False


def restore_redirected_output():
    """Restore windowed Python output streams inherited as pipes or files."""
    if os.name != "nt":
        return sys.stdout is not None
    missing = [(name, handle_id) for name, handle_id in (("stdout", -11), ("stderr", -12))
               if getattr(sys, name) is None]
    if not missing:
        return True
    try:
        import msvcrt
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetStdHandle.argtypes = [wt.DWORD]
        kernel.GetStdHandle.restype = wt.HANDLE
        kernel.GetFileType.argtypes = [wt.HANDLE]
        kernel.GetFileType.restype = wt.DWORD
        kernel.GetCurrentProcess.argtypes = []
        kernel.GetCurrentProcess.restype = wt.HANDLE
        kernel.DuplicateHandle.argtypes = [wt.HANDLE, wt.HANDLE, wt.HANDLE, POINTER(wt.HANDLE),
                                          wt.DWORD, wt.BOOL, wt.DWORD]
        kernel.DuplicateHandle.restype = wt.BOOL
        kernel.CloseHandle.argtypes = [wt.HANDLE]
        kernel.CloseHandle.restype = wt.BOOL
        process = kernel.GetCurrentProcess()
    except (AttributeError, ImportError, OSError, ValueError):
        return sys.stdout is not None
    for name, handle_id in missing:
        duplicate = wt.HANDLE()
        owns_handle = False
        fd = None
        try:
            handle = kernel.GetStdHandle(handle_id)
            if handle in (None, 0, c_void_p(-1).value):
                continue
            if (kernel.GetFileType(handle) & 0x7fff) not in (1, 3):  # FILE_TYPE_DISK / PIPE
                continue  # Attached console handles use the existing interactive fallback.
            if not kernel.DuplicateHandle(process, handle, process, byref(duplicate), 0, False, 2):
                continue  # DUPLICATE_SAME_ACCESS; never transfer ownership of the original.
            owns_handle = True
            fd = msvcrt.open_osfhandle(duplicate.value, os.O_WRONLY | os.O_BINARY)
            owns_handle = False  # The CRT descriptor now owns the duplicated handle.
            stream = os.fdopen(fd, "w", encoding="utf-8", errors="replace", buffering=1)
            fd = None  # The Python stream now owns the descriptor.
            setattr(sys, name, stream)
        except (AttributeError, OSError, ValueError):
            if fd is not None:
                _try(os.close, fd)
            elif owns_handle:
                _try(kernel.CloseHandle, duplicate.value)
    return sys.stdout is not None


IS_ADMIN = bool(_try(lambda: ctypes.windll.shell32.IsUserAnAdmin(), default=0))


# --------------------------------------------------------------------------------------- PDH (perf counters)
def _open_pdh():
    _pdh = ctypes.WinDLL("pdh")
    _pdh.PdhOpenQueryW.argtypes = [wt.LPCWSTR, c_size_t, POINTER(c_void_p)]
    _pdh.PdhOpenQueryW.restype = c_uint32
    _pdh.PdhAddEnglishCounterW.argtypes = [c_void_p, wt.LPCWSTR, c_size_t, POINTER(c_void_p)]
    _pdh.PdhAddEnglishCounterW.restype = c_uint32
    _pdh.PdhCollectQueryData.argtypes = [c_void_p]
    _pdh.PdhCollectQueryData.restype = c_uint32
    _pdh.PdhGetFormattedCounterArrayW.argtypes = [c_void_p, wt.DWORD, POINTER(wt.DWORD), POINTER(wt.DWORD), c_void_p]
    _pdh.PdhGetFormattedCounterArrayW.restype = c_uint32
    _pdh.PdhCloseQuery.argtypes = [c_void_p]
    return _pdh


PDH_FMT_DOUBLE = 0x200
PDH_FMT_NOCAP100 = 0x8000
PDH_MORE_DATA = 0x800007D2


class _FmtValue(Structure):
    class _U(Union):
        _fields_ = [("longValue", c_long), ("doubleValue", c_double), ("largeValue", c_longlong),
                    ("AnsiStringValue", ctypes.c_char_p), ("WideStringValue", ctypes.c_wchar_p)]
    _anonymous_ = ("u",)
    _fields_ = [("CStatus", wt.DWORD), ("u", _U)]


class _FmtItem(Structure):
    _fields_ = [("szName", wt.LPWSTR), ("FmtValue", _FmtValue)]


class Pdh:
    PATHS = {
        "pmem_ded": r"\GPU Process Memory(*)\Dedicated Usage",
        "pmem_sh": r"\GPU Process Memory(*)\Shared Usage",
        "pmem_commit": r"\GPU Process Memory(*)\Total Committed",
        "pmem_local": r"\GPU Process Memory(*)\Local Usage",
        "pmem_nonlocal": r"\GPU Process Memory(*)\Non Local Usage",
        "eng": r"\GPU Engine(*)\Utilization Percentage",
        "amem_ded": r"\GPU Adapter Memory(*)\Dedicated Usage",
        "amem_sh": r"\GPU Adapter Memory(*)\Shared Usage",
        "amem_commit": r"\GPU Adapter Memory(*)\Total Committed",
    }

    def __init__(self):
        self._pdh = _open_pdh()
        self.q = c_void_p()
        st = self._pdh.PdhOpenQueryW(None, 0, byref(self.q))
        if st:
            raise OSError(f"PdhOpenQuery failed 0x{st:08X}")
        self.c, self.err = {}, {}
        for k, p in self.PATHS.items():
            h = c_void_p()
            st = self._pdh.PdhAddEnglishCounterW(self.q, p, 0, byref(h))
            if st == 0:
                self.c[k] = h
            else:
                self.err[k] = st

    def collect(self):
        return self._pdh.PdhCollectQueryData(self.q)

    def array(self, k):
        h = self.c.get(k)
        if not h:
            return []
        size, cnt = wt.DWORD(0), wt.DWORD(0)
        fmt = PDH_FMT_DOUBLE | PDH_FMT_NOCAP100
        st = self._pdh.PdhGetFormattedCounterArrayW(h, fmt, byref(size), byref(cnt), None)
        if st != PDH_MORE_DATA or size.value == 0:
            return []
        buf = create_string_buffer(size.value)
        st = self._pdh.PdhGetFormattedCounterArrayW(h, fmt, byref(size), byref(cnt), buf)
        if st != 0:
            return []
        items = cast(buf, POINTER(_FmtItem))
        out = []
        for i in range(cnt.value):
            it = items[i]
            if it.FmtValue.CStatus in (0, 1):  # VALID_DATA, NEW_DATA
                out.append((it.szName, it.FmtValue.doubleValue))
        return out

    def close(self):
        _try(self._pdh.PdhCloseQuery, self.q)


RX_PROC = re.compile(r"^pid_(\d+)_luid_(0x[0-9A-Fa-f]+_0x[0-9A-Fa-f]+)_phys_(\d+)(?:_eng_(\d+)_engtype_(.+))?$")
RX_ADPT = re.compile(r"^luid_(0x[0-9A-Fa-f]+_0x[0-9A-Fa-f]+)_phys_(\d+)$")

ENG_NORM = {"3D": "3D", "Compute": "Compute", "Copy": "Copy", "VideoDecode": "VDec", "VideoEncode": "VEnc",
            "Video": "Video", "VR": "VR", "Timer": "Timer", "High": "High", "Security": "Sec"}


def eng_norm(t):
    if t in ENG_NORM:
        return ENG_NORM[t]
    base = re.sub(r"_\d+$", "", t)
    if base in ENG_NORM:
        return ENG_NORM[base]
    if base.startswith("JPEG"):
        return "JPEG"
    if base.startswith("OFA"):
        return "OFA"
    if base.startswith("Security"):
        return "Sec"
    return base[:8]


# --------------------------------------------------------------------------------------- D3DKMT adapter mapping
def enum_adapters():
    """Returns list of dicts {luid, name, bus, dev, fn} for every WDDM adapter."""
    out = []
    try:
        gdi = ctypes.WinDLL("gdi32")

        class LUID(Structure):
            _fields_ = [("Low", wt.DWORD), ("High", wt.LONG)]

        class AI(Structure):
            _fields_ = [("h", c_uint), ("luid", LUID), ("src", c_ulong), ("prec", c_int)]

        class EA2(Structure):
            _fields_ = [("n", c_ulong), ("p", POINTER(AI))]

        class ADDR(Structure):
            _fields_ = [("bus", c_uint), ("dev", c_uint), ("fn", c_uint)]

        class REG(Structure):
            _fields_ = [("s", ctypes.c_wchar * 260), ("b", ctypes.c_wchar * 260), ("d", ctypes.c_wchar * 260),
                        ("c", ctypes.c_wchar * 260)]

        class QAI(Structure):
            _fields_ = [("h", c_uint), ("t", c_uint), ("p", c_void_p), ("sz", c_uint)]

        class CA(Structure):
            _fields_ = [("h", c_uint)]

        e = EA2()
        if gdi.D3DKMTEnumAdapters2(byref(e)) != 0 or e.n == 0:
            return out
        arr = (AI * e.n)()
        e.p = arr
        if gdi.D3DKMTEnumAdapters2(byref(e)) != 0:
            return out
        for i in range(e.n):
            a = arr[i]
            ad, rg = ADDR(), REG()
            q = QAI(a.h, 6, addressof(ad), sizeof(ad))  # KMTQAITYPE_ADAPTERADDRESS
            s1 = gdi.D3DKMTQueryAdapterInfo(byref(q))
            q = QAI(a.h, 8, addressof(rg), sizeof(rg))  # KMTQAITYPE_ADAPTERREGISTRYINFO
            s2 = gdi.D3DKMTQueryAdapterInfo(byref(q))
            out.append({"luid": f"luid_0x{a.luid.High:08x}_0x{a.luid.Low:08x}",
                        "name": rg.s if s2 == 0 and rg.s else "(software/unknown adapter)",
                        "bus": ad.bus if s1 == 0 else None, "dev": ad.dev if s1 == 0 else None,
                        "fn": ad.fn if s1 == 0 else None})
            gdi.D3DKMTCloseAdapter(byref(CA(a.h)))
    except Exception:
        pass
    return out


# --------------------------------------------------------------------------------------- NVAPI (best effort)
class NvApi:
    IDS = {"Initialize": 0x0150E828, "EnumPhysicalGPUs": 0xE5AC921F, "GetBusId": 0x1BE0B8E5,
           "GetTachReading": 0x5F608315, "ClientFanCoolersGetStatus": 0x35AED5E8,
           "ThermalGetSensors": 0x65FE3AAD, "ClientVoltRailsGetStatus": 0x465F9BCF,
           "GetDynamicPstatesInfoEx": 0x60DED2ED}

    def __init__(self, bus_id):
        self.ok = False
        self.h = None
        self.therm_ver = None
        try:
            self.dll = ctypes.WinDLL("nvapi64")
            qi = self.dll.nvapi_QueryInterface
            qi.restype = c_void_p
            qi.argtypes = [c_uint]

            def get(name, *argtypes):
                p = qi(self.IDS[name])
                return ctypes.CFUNCTYPE(c_int, *argtypes)(p) if p else None

            init = get("Initialize")
            if not init or init() != 0:
                return
            enum = get("EnumPhysicalGPUs", c_void_p, POINTER(c_uint))
            hs, cnt = (c_void_p * 64)(), c_uint(0)
            if not enum or enum(hs, byref(cnt)) != 0 or cnt.value == 0:
                return
            getbus = get("GetBusId", c_void_p, POINTER(c_uint))
            for i in range(cnt.value):
                b = c_uint(0)
                if getbus and getbus(hs[i], byref(b)) == 0 and b.value == bus_id:
                    self.h = hs[i]
                    break
            if self.h is None:
                self.h = hs[0]
            self.tach = get("GetTachReading", c_void_p, POINTER(c_uint))
            self.fans = get("ClientFanCoolersGetStatus", c_void_p, c_void_p)
            self.therm = get("ThermalGetSensors", c_void_p, c_void_p)
            self.volt = get("ClientVoltRailsGetStatus", c_void_p, c_void_p)
            self.dyn = get("GetDynamicPstatesInfoEx", c_void_p, c_void_p)
            self.ok = True
        except Exception:
            self.ok = False

    @staticmethod
    def _buf(version, mask=None):
        buf = create_string_buffer(8192)
        memmove(buf, bytes(c_uint32(version)), 4)
        if mask is not None:
            memmove(addressof(buf) + 4, bytes(c_uint32(mask)), 4)
        return buf

    def sample(self):
        d = {"fan_rpm": [], "volt_mv": None, "dyn": {}, "therm": {}, "tach": None}
        if not self.ok:
            return d
        try:
            if self.fans:
                buf = self._buf(1704 | (1 << 16))
                if self.fans(self.h, buf) == 0:
                    n = c_uint32.from_buffer_copy(buf, 4).value
                    for k in range(min(n, 8)):
                        o = 40 + k * 52
                        v = [c_uint32.from_buffer_copy(buf, o + 4 * j).value for j in range(5)]
                        if v[1] < 20000:
                            d["fan_rpm"].append({"id": v[0], "rpm": v[1], "min": v[2], "max": v[3], "level": v[4]})
        except Exception:
            pass
        try:
            if self.tach:
                v = c_uint(0)
                if self.tach(self.h, byref(v)) == 0 and v.value < 20000:
                    d["tach"] = v.value
        except Exception:
            pass
        try:
            if self.volt:
                buf = self._buf(76 | (1 << 16))
                if self.volt(self.h, buf) == 0:
                    uv = c_uint32.from_buffer_copy(buf, 40).value
                    if 100000 < uv < 2000000:
                        d["volt_mv"] = uv / 1000.0
        except Exception:
            pass
        try:
            if self.dyn:
                buf = self._buf(72 | (1 << 16))
                if self.dyn(self.h, buf) == 0:
                    names = ["GPU", "FB", "VID", "BUS"]
                    for j in range(4):
                        present = c_uint32.from_buffer_copy(buf, 8 + 8 * j).value
                        val = c_uint32.from_buffer_copy(buf, 12 + 8 * j).value
                        if present and val <= 100:
                            d["dyn"][names[j]] = val
        except Exception:
            pass
        try:
            if self.therm:
                # NV_GPU_THERMAL_SENSORS v2 = 168 bytes: version, mask, 8 reserved, 32 x int32 (1/256 degC)
                for mask in (0xFFFFFFFF, 0x3FF, 0x3):
                    buf = self._buf(168 | (2 << 16), mask)
                    if self.therm(self.h, buf) == 0:
                        for j in range(32):
                            t = c_int32.from_buffer_copy(buf, 40 + 4 * j).value / 256.0
                            if 1.0 < t < 150.0:
                                d["therm"][j] = t
                        break
        except Exception:
            pass
        return d


# --------------------------------------------------------------------------------------- NVML device
ARCH = {2: "Kepler", 3: "Maxwell", 4: "Pascal", 5: "Volta", 6: "Turing", 7: "Ampere", 8: "Ada", 9: "Hopper",
        10: "Blackwell"}
BRAND = {0: "Unknown", 1: "Quadro", 2: "Tesla", 3: "NVS", 4: "GRID", 5: "GeForce", 6: "Titan", 12: "Quadro RTX",
         13: "NVIDIA RTX", 14: "NVIDIA", 15: "GeForce RTX", 16: "Titan RTX"}
DRVMODEL = {0: "WDDM", 1: "TCC", 2: "MCDM"}
BUSTYPE = {0: "Unknown", 1: "PCI", 2: "PCIe", 3: "FPCI", 4: "AGP"}
PSOURCE = {0: "AC", 1: "Battery", 2: "Undersized"}

def _nv_reasons():
    reasons = []
    for _n in dir(nv):
        if _n.startswith("nvmlClocksEventReason") and _n not in ("nvmlClocksEventReasonAll", "nvmlClocksEventReasonNone"):
            reasons.append((getattr(nv, _n), _n.replace("nvmlClocksEventReason", "")))
    for _bit, _name in ((0x200, "BoardLimit"), (0x400, "Reliability")):
        if not any(b == _bit for b, _ in reasons):
            reasons.append((_bit, _name))
    reasons.sort()
    return reasons


def __getattr__(name):
    """Keep legacy constant lists inspectable before the first GPU session."""
    if name not in ("REASONS", "CLOCKS", "VIOL"):
        raise AttributeError(name)
    _configure_nvml()
    return globals()[name]


def decode_reasons(mask):
    if mask is None:
        return "-"
    if mask == 0:
        return "none"
    out, rest = [], mask
    _configure_nvml()
    for bit, name in REASONS:
        if mask & bit:
            out.append(name)
            rest &= ~bit
    if rest:
        out.append(f"0x{rest:x}")
    return ", ".join(out)


def _configure_nvml():
    """Lazy and idempotent, including on hosts without the Python binding."""
    if all(key in globals() for key in ("CLOCKS", "VIOL", "REASONS")):
        return

    def constants(prefix, names):
        return [(label, getattr(nv, prefix + suffix)) for label, suffix in names
                if hasattr(nv, prefix + suffix)]

    clocks = constants("NVML_CLOCK_", (("gfx", "GRAPHICS"), ("sm", "SM"), ("mem", "MEM"), ("video", "VIDEO")))
    viol = constants("NVML_PERF_POLICY_", (
        ("power", "POWER"), ("thermal", "THERMAL"), ("sync_boost", "SYNC_BOOST"),
        ("board_limit", "BOARD_LIMIT"), ("low_util", "LOW_UTILIZATION"), ("reliability", "RELIABILITY"),
        ("app_clocks", "TOTAL_APP_CLOCKS"), ("base_clocks", "TOTAL_BASE_CLOCKS")))
    globals().setdefault("CLOCKS", clocks)
    globals().setdefault("VIOL", viol)
    globals().setdefault("REASONS", _nv_reasons())


THRESH = [("shutdown", "NVML_TEMPERATURE_THRESHOLD_SHUTDOWN"), ("slowdown", "NVML_TEMPERATURE_THRESHOLD_SLOWDOWN"),
          ("gpu_max", "NVML_TEMPERATURE_THRESHOLD_GPU_MAX"), ("mem_max", "NVML_TEMPERATURE_THRESHOLD_MEM_MAX"),
          ("acoustic_min", "NVML_TEMPERATURE_THRESHOLD_ACOUSTIC_MIN"),
          ("acoustic_curr", "NVML_TEMPERATURE_THRESHOLD_ACOUSTIC_CURR"),
          ("acoustic_max", "NVML_TEMPERATURE_THRESHOLD_ACOUSTIC_MAX"),
          ("gps_curr", "NVML_TEMPERATURE_THRESHOLD_GPS_CURR")]


class Gpu:
    def __init__(self, idx):
        _configure_nvml()
        self.idx = idx
        self.h = nv.nvmlDeviceGetHandleByIndex(idx)
        self.static = self._static()
        self.nvapi = NvApi(self.static.get("bus") or 0)
        self.prev_energy = None
        self.prev_viol = {}
        self.prev_t = None
        self.pu_last_ts = 0
        self.pu = {}  # pid -> sample dict

    def _static(self):
        h = self.h
        s = {}
        s["name"] = _try(nv.nvmlDeviceGetName, h, default="NVIDIA GPU")
        s["driver"] = _try(nv.nvmlSystemGetDriverVersion)
        s["nvml"] = _try(nv.nvmlSystemGetNVMLVersion)
        cu = _try(nv.nvmlSystemGetCudaDriverVersion_v2)
        s["cuda"] = f"{cu // 1000}.{(cu % 1000) // 10}" if cu else None
        pci = _try(nv.nvmlDeviceGetPciInfo_v3, h)
        if pci:
            s["busid"] = pci.busId
            s["bus"], s["dev"], s["domain"] = pci.bus, pci.device, pci.domain
            s["pci_devid"] = f"0x{pci.pciDeviceId:08X}"
            s["pci_subsys"] = f"0x{pci.pciSubSystemId:08X}"
        s["uuid"] = _try(nv.nvmlDeviceGetUUID, h)
        s["vbios"] = _try(nv.nvmlDeviceGetVbiosVersion, h)
        s["arch"] = ARCH.get(_try(nv.nvmlDeviceGetArchitecture, h), "?")
        s["brand"] = BRAND.get(_try(nv.nvmlDeviceGetBrand, h), "?")
        cc = _try(nv.nvmlDeviceGetCudaComputeCapability, h)
        s["cc"] = f"{cc[0]}.{cc[1]}" if cc else None
        s["cores"] = _try(nv.nvmlDeviceGetNumGpuCores, h)
        s["bus_width"] = _try(nv.nvmlDeviceGetMemoryBusWidth, h)
        s["bus_type"] = BUSTYPE.get(_try(nv.nvmlDeviceGetBusType, h), "?")
        dm = _try(nv.nvmlDeviceGetDriverModel, h)
        s["driver_model"] = DRVMODEL.get(dm[0], str(dm[0])) if dm else None
        s["compute_mode"] = _try(nv.nvmlDeviceGetComputeMode, h)
        s["display_mode"] = _try(nv.nvmlDeviceGetDisplayMode, h)
        s["display_active"] = _try(nv.nvmlDeviceGetDisplayActive, h)
        s["num_fans"] = _try(nv.nvmlDeviceGetNumFans, h, default=0)
        mm = _try(nv.nvmlDeviceGetMinMaxFanSpeed, h)
        s["fan_min"], s["fan_max"] = (mm[0], mm[1]) if mm else (None, None)
        for key, ct in CLOCKS:
            s[f"clk_{key}_max"] = _try(nv.nvmlDeviceGetMaxClockInfo, h, ct)
            s[f"clk_{key}_app"] = _try(nv.nvmlDeviceGetApplicationsClock, h, ct)
            s[f"clk_{key}_boost"] = _try(nv.nvmlDeviceGetMaxCustomerBoostClock, h, ct)
        s["power_default"] = _try(nv.nvmlDeviceGetPowerManagementDefaultLimit, h)
        pc = _try(nv.nvmlDeviceGetPowerManagementLimitConstraints, h)
        s["power_min"], s["power_max"] = (pc[0], pc[1]) if pc else (None, None)
        for key, cname in THRESH:
            c = getattr(nv, cname, None)
            s[f"thr_{key}"] = _try(nv.nvmlDeviceGetTemperatureThreshold, h, c) if c is not None else None
        s["pcie_gen_max"] = _try(nv.nvmlDeviceGetMaxPcieLinkGeneration, h)
        s["pcie_gen_gpu_max"] = _try(nv.nvmlDeviceGetGpuMaxPcieLinkGeneration, h)
        s["pcie_width_max"] = _try(nv.nvmlDeviceGetMaxPcieLinkWidth, h)
        s["adaptive_clock"] = _try(nv.nvmlDeviceGetAdaptiveClockInfoStatus, h)
        s["board_id"] = _try(nv.nvmlDeviceGetBoardId, h)
        s["multi_gpu_board"] = _try(nv.nvmlDeviceGetMultiGpuBoard, h)
        s["persistence"] = _try(nv.nvmlDeviceGetPersistenceMode, h)
        s["ecc"] = _try(nv.nvmlDeviceGetEccMode, h)
        s["gsp_mode"] = _try(nv.nvmlDeviceGetGspFirmwareMode, h)
        s["gsp_version"] = _try(nv.nvmlDeviceGetGspFirmwareVersion, h)
        for key, cname in (("h264", "NVML_ENCODER_QUERY_H264"), ("hevc", "NVML_ENCODER_QUERY_HEVC"),
                           ("av1", "NVML_ENCODER_QUERY_AV1")):
            c = getattr(nv, cname, None)
            s[f"enc_cap_{key}"] = _try(nv.nvmlDeviceGetEncoderCapacity, h, c) if c is not None else None
        b = _try(nv.nvmlDeviceGetBAR1MemoryInfo, h)
        s["bar1_total"] = b.bar1Total if b else None
        return s

    def sample(self):
        h = self.h
        now = time.time()
        d = {"t": now}
        d["temp"] = _try(nv.nvmlDeviceGetTemperature, h, nv.NVML_TEMPERATURE_GPU)
        d["tlimit_margin"] = _try(nv.nvmlDeviceGetMarginTemperature, h)
        ts = _try(nv.nvmlDeviceGetThermalSettings, h, getattr(nv, "NVML_THERMAL_TARGET_ALL", 15))
        d["thermal_sensors"] = []
        if ts:
            for sdef in ts:
                try:
                    if sdef.target != 0 or sdef.currentTemp:
                        d["thermal_sensors"].append((sdef.target, sdef.controller, sdef.currentTemp, sdef.defaultMinTemp,
                                                     sdef.defaultMaxTemp))
                except Exception:
                    pass
        fans = []
        for i in range(self.static.get("num_fans") or 0):
            fans.append({"pct": _try(nv.nvmlDeviceGetFanSpeed_v2, h, i), "target": _try(nv.nvmlDeviceGetTargetFanSpeed, h, i),
                         "policy": _try(nv.nvmlDeviceGetFanControlPolicy_v2, h, i)})
        d["fans"] = fans
        d["fan_rpm_nvml"] = _try(nv.nvmlDeviceGetFanSpeedRPM, h)
        for key, ct in CLOCKS:
            d[f"clk_{key}"] = _try(nv.nvmlDeviceGetClockInfo, h, ct)
        d["gpc_offset"] = _try(nv.nvmlDeviceGetGpcClkVfOffset, h)
        d["mem_offset"] = _try(nv.nvmlDeviceGetMemClkVfOffset, h)
        d["reasons"] = _try(nv.nvmlDeviceGetCurrentClocksEventReasons, h)
        if d["reasons"] is None:
            d["reasons"] = _try(nv.nvmlDeviceGetCurrentClocksThrottleReasons, h)
        d["pstate"] = _try(nv.nvmlDeviceGetPerformanceState, h)
        u = _try(nv.nvmlDeviceGetUtilizationRates, h)
        d["util_gpu"] = u.gpu if u else None
        d["util_mem"] = u.memory if u else None
        for key, fn in (("enc", nv.nvmlDeviceGetEncoderUtilization), ("dec", nv.nvmlDeviceGetDecoderUtilization),
                        ("jpg", nv.nvmlDeviceGetJpgUtilization), ("ofa", nv.nvmlDeviceGetOfaUtilization)):
            r = _try(fn, h)
            d[f"util_{key}"] = r[0] if r else None
        es = _try(nv.nvmlDeviceGetEncoderStats, h)
        d["enc_sessions"], d["enc_fps"], d["enc_latency"] = (es[0], es[1], es[2]) if es else (None, None, None)
        mi = _try(nv.nvmlDeviceGetMemoryInfo, h, nv.nvmlMemory_v2)
        if mi is not None:
            d["mem_total"], d["mem_used"], d["mem_free"], d["mem_reserved"] = mi.total, mi.used, mi.free, mi.reserved
        else:
            mi = _try(nv.nvmlDeviceGetMemoryInfo, h)
            d["mem_total"], d["mem_used"], d["mem_free"], d["mem_reserved"] = (mi.total, mi.used, mi.free, None) if mi else (None,) * 4
        b = _try(nv.nvmlDeviceGetBAR1MemoryInfo, h)
        d["bar1_used"] = b.bar1Used if b else None
        d["power"] = _try(nv.nvmlDeviceGetPowerUsage, h)
        d["power_limit"] = _try(nv.nvmlDeviceGetPowerManagementLimit, h)
        d["power_enforced"] = _try(nv.nvmlDeviceGetEnforcedPowerLimit, h)
        d["power_instant"] = d["power_avg"] = None
        fids = [getattr(nv, "NVML_FI_DEV_POWER_INSTANT", None), getattr(nv, "NVML_FI_DEV_POWER_AVERAGE", None)]
        if all(f is not None for f in fids):
            fv = _try(nv.nvmlDeviceGetFieldValues, h, fids)
            if fv:
                for f, key in zip(fv, ("power_instant", "power_avg")):
                    if f.nvmlReturn == 0:
                        d[key] = f.value.uiVal
        e = _try(nv.nvmlDeviceGetTotalEnergyConsumption, h)
        d["energy_mj"] = e
        d["power_energy_avg"] = None
        if e is not None and self.prev_energy is not None and self.prev_t and now > self.prev_t:
            d["power_energy_avg"] = (e - self.prev_energy) / ((now - self.prev_t) * 1000.0)
        self.prev_energy, self.prev_t = e, now
        d["power_source"] = PSOURCE.get(_try(nv.nvmlDeviceGetPowerSource, h), None)
        d["viol"] = {}
        for key, pol in VIOL:
            v = _try(nv.nvmlDeviceGetViolationStatus, h, pol)
            if v is None:
                continue
            p = self.prev_viol.get(key)
            if p and v.referenceTime > p[0]:
                d["viol"][key] = max(0.0, (v.violationTime - p[1]) / ((v.referenceTime - p[0]) * 1000.0) * 100.0)
            self.prev_viol[key] = (v.referenceTime, v.violationTime)
        d["pcie_gen"] = _try(nv.nvmlDeviceGetCurrPcieLinkGeneration, h)
        d["pcie_width"] = _try(nv.nvmlDeviceGetCurrPcieLinkWidth, h)
        d["pcie_tx"] = _try(nv.nvmlDeviceGetPcieThroughput, h, nv.NVML_PCIE_UTIL_TX_BYTES)
        d["pcie_rx"] = _try(nv.nvmlDeviceGetPcieThroughput, h, nv.NVML_PCIE_UTIL_RX_BYTES)
        d["pcie_replay"] = _try(nv.nvmlDeviceGetPcieReplayCounter, h)
        d["pcie_speed"] = _try(nv.nvmlDeviceGetPcieSpeed, h)
        cp = _try(nv.nvmlDeviceGetComputeRunningProcesses, h, default=[]) or []
        gp = _try(nv.nvmlDeviceGetGraphicsRunningProcesses, h, default=[]) or []
        d["compute_pids"] = {p.pid: p.usedGpuMemory for p in cp}
        d["graphics_pids"] = {p.pid: p.usedGpuMemory for p in gp}
        # per-process SM/mem/enc/dec utilisation samples
        try:
            samples = nv.nvmlDeviceGetProcessUtilization(h, self.pu_last_ts)
            for s in samples:
                if s.timeStamp > self.pu_last_ts:
                    self.pu_last_ts = s.timeStamp
                self.pu[s.pid] = {"sm": s.smUtil, "mem": s.memUtil, "enc": s.encUtil, "dec": s.decUtil, "ts": s.timeStamp}
        except Exception:
            pass
        cutoff = now * 1e6 - 6e6
        self.pu = {pid: v for pid, v in self.pu.items() if v["ts"] > cutoff}
        d["proc_util"] = dict(self.pu)
        d["nvapi"] = self.nvapi.sample()
        return d


# --------------------------------------------------------------------------------------- process enrichment
class ProcCache:
    def __init__(self):
        self.d = {}
        self.lock = threading.Lock()
        self.queue = []
        self._stop_event = threading.Event()
        self.t = threading.Thread(target=self._worker, daemon=True)
        self.t.start()

    def close(self, timeout=2.0):
        self._stop_event.set()
        with self.lock:
            self.queue.clear()
        if self.t.ident is not None and self.t is not threading.current_thread():
            self.t.join(timeout=timeout)

    @staticmethod
    def _running(p, created=None):
        try:
            # Unlike pid_exists(), this also checks the Process object's creation time.
            if not p.is_running():
                return False
            # psutil's fast Windows identity can lack a creation time for protected processes.
            if getattr(p, "_ident", (None, created))[1] is None:
                if created is None:
                    return None
                return psutil.Process(p.pid).create_time() == created
            return True
        except psutil.NoSuchProcess:
            return False
        except Exception:
            return None  # protected processes may not allow an identity check

    def get(self, pid, ppid=None, *, check_identity=True):
        with self.lock:
            e = self.d.get(pid)
        if e is not None:
            if not check_identity:
                return e
            p = e.get("proc")
            if not e["gone"]:
                if p is None or time.perf_counter() < e.get("identity_next", 0):
                    return e
                t0 = time.perf_counter()
                if self._running(p, e.get("created")) is not False:
                    if time.perf_counter() - t0 > 0.03:
                        e["identity_next"] = time.perf_counter() + 10.0
                    return e
        e = {"pid": pid, "name": None, "exe": None, "cmdline": None, "denied": False, "created": None, "ppid": ppid,
             "parent": None, "user": None, "cwd": None, "stack": None, "stack_t": 0, "cpu": None, "rss": None,
             "threads": None, "proc": None, "gone": False, "slow": False, "skip": 0, "scanning": False}
        try:
            p = psutil.Process(pid)
            e["proc"] = p
            with p.oneshot():
                e["name"] = p.name()
                e["created"] = _try(p.create_time)
                try:
                    e["exe"] = p.exe()
                except Exception:
                    e["denied"] = True
                try:
                    e["cmdline"] = p.cmdline()
                except Exception:
                    e["denied"] = True
                _try(p.cpu_percent)
                e["cpu_t"] = time.time()
        except psutil.NoSuchProcess:
            e["name"] = f"(exited {pid})"
            e["gone"] = True
        except Exception:
            e["name"] = f"pid {pid}"
            e["denied"] = True
        if pid == 0:
            e["name"] = "System Idle / pid 0"
        elif pid == 4:
            e["name"] = "System"
        with self.lock:
            self.d[pid] = e
            self.queue = [job for job in self.queue if job[0] != pid]
        return e

    def tick(self, pids):
        """pids: iterable ordered by importance (biggest VRAM first) so background scans hit those first."""
        now = time.time()
        pids = list(pids)
        active = set(pids)
        with self.lock:
            # GPU counters already define the active set; inactive processes need no retained metadata.
            for pid in list(self.d):
                if pid not in active:
                    del self.d[pid]
            self.queue = [(pid, e) for pid, e in self.queue if self.d.get(pid) is e]
        entries, new = [], []
        for pid in pids:
            old = self.d.get(pid)
            e = self.get(pid)
            entries.append((pid, e))
            if e is not old:
                new.append(e)
        if new:
            # one snapshot for all new pids; psutil's per-process ppid() on Windows enumerates everything each call
            pm = _try(getattr(psutil, "_pswindows").ppid_map, default={}) or {}
            for e in new:
                e["ppid"] = pm.get(e["pid"])
        for pid, e in entries:
            p = e.get("proc")
            if p is None or e["gone"]:
                continue
            if e["slow"] and e["skip"] > 0:
                e["skip"] -= 1  # protected processes fall back to a slow full-system query; refresh them rarely
                continue
            t0 = time.perf_counter()
            try:
                with p.oneshot():
                    if now - (e.get("cpu_t") or 0) >= 0.5:
                        e["cpu"] = min(100.0, p.cpu_percent() / NCPU)
                        e["cpu_t"] = now
                    e["rss"] = p.memory_info().rss
                    if e["cmdline"] is None and not e["denied"]:
                        e["cmdline"] = _try(p.cmdline)
            except psutil.NoSuchProcess:
                e["gone"] = True
                e["cpu"] = e["rss"] = None
            except Exception:
                pass
            if time.perf_counter() - t0 > 0.03:
                e["slow"] = True
                e["skip"] = 10
            if e["stack"] is None or now - e["stack_t"] > 60:
                with self.lock:
                    if not e["gone"] and not e["scanning"] and not any(job[1] is e for job in self.queue):
                        self.queue.append((pid, e))

    def _scan(self, pid, e):
        """Publish metadata only while both the process identity and cache entry still match."""
        p = e.get("proc")
        with self.lock:
            if self._stop_event.is_set() or self.d.get(pid) is not e or e["gone"] or p is None:
                return False
        if self._running(p, e.get("created")) is False:
            with self.lock:
                if self.d.get(pid) is e:
                    e["gone"] = True
                    e["cpu"] = e["rss"] = None
            return False
        updates = {}
        if e.get("parent") is None and e.get("ppid"):
            updates["parent"] = _try(lambda: psutil.Process(e["ppid"]).name()) or ""
        hints = {}
        try:
            for mm in p.memory_maps(grouped=True):
                b = os.path.basename(mm.path).lower()
                for sub, label, prio in STACK_HINTS:
                    if not label:
                        continue
                    if (b.startswith(sub) if len(sub) <= 5 else sub in b):
                        hints[label] = min(prio, hints.get(label, 99))
            updates["stack"] = [k for k, _ in sorted(hints.items(), key=lambda kv: kv[1])]
        except psutil.NoSuchProcess:
            updates["gone"] = True
            updates["stack"] = []
            updates["cpu"] = updates["rss"] = None
        except Exception:
            updates["stack"] = ["?"] if not IS_ADMIN else []
        if e.get("cwd") is None:
            updates["cwd"] = _try(p.cwd) or ""
        if not e.get("cmdline") and not e.get("denied"):
            updates["cmdline"] = _try(p.cmdline)
        updates["stack_t"] = time.time()
        running = self._running(p, e.get("created"))
        with self.lock:
            if self._stop_event.is_set() or self.d.get(pid) is not e:
                return False
            if running is False:
                e["gone"] = True
                e["cpu"] = e["rss"] = None
                return False
            e.update(updates)
        return True

    def _worker(self):
        if self._stop_event.wait(1.5):  # let the first frame appear before heavy DLL scans start
            return
        while not self._stop_event.is_set():
            job = None
            with self.lock:
                if self.queue:
                    job = self.queue.pop(0)
                    job[1]["scanning"] = True
            if job is None:
                self._stop_event.wait(0.2)
                continue
            pid, e = job
            try:
                self._scan(pid, e)
            finally:
                with self.lock:
                    e["scanning"] = False
            self._stop_event.wait(0.25)  # memory_maps holds the GIL for ~80 ms; keep the main loop responsive


# --------------------------------------------------------------------------------------- local AI servers
class AiServers(threading.Thread):
    def __init__(self, interval=3.0):
        super().__init__(daemon=True)
        self.interval = interval
        self.ollama, self.ollama_err = [], None
        self.lms, self.lms_err = [], None
        self.ollama_version = None
        self._stop_event = threading.Event()
        self.start()

    def close(self, timeout=2.0):
        self._stop_event.set()
        if self.ident is not None and self is not threading.current_thread():
            self.join(timeout=timeout)

    @staticmethod
    def _get(url, timeout=1.0):
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))

    def run(self):
        while not self._stop_event.is_set():
            try:
                j = self._get("http://localhost:11434/api/ps")
                self.ollama = j.get("models", []) or []
                self.ollama_err = None
                if self.ollama_version is None and not self._stop_event.is_set():
                    self.ollama_version = _try(lambda: self._get("http://localhost:11434/api/version").get("version"))
            except Exception as ex:
                self.ollama, self.ollama_err = [], type(ex).__name__
            if self._stop_event.is_set():
                break
            try:
                j = self._get("http://localhost:1234/api/v0/models")
                self.lms = [m for m in j.get("data", []) if m.get("state") == "loaded"]
                self.lms_err = None
            except Exception as ex:
                self.lms, self.lms_err = [], type(ex).__name__
            self._stop_event.wait(self.interval)


# --------------------------------------------------------------------------------------- data assembly
class State:
    def __init__(self, gpu, pdh, pcache, ai):
        self.gpu, self.pdh, self.pcache, self.ai = gpu, pdh, pcache, ai
        self.adapters = enum_adapters()
        st = gpu.static
        # A name is not enough to identify the selected card on multi-GPU systems.
        # Require a unique PCI match; otherwise keep device-level NVML data only.
        matches = [a for a in self.adapters
                   if st.get("bus") is not None and st.get("dev") is not None
                   and a["bus"] == st["bus"] and a["dev"] == st["dev"]]
        self.nv_luid = matches[0]["luid"] if len(matches) == 1 else None
        self.attribution_error = (None if self.nv_luid else
                                  "GPU adapter mapping unavailable: process memory and engine usage unavailable")
        self.luid_names = {a["luid"]: a["name"] for a in self.adapters}
        self.sort = "vram"
        self.show_all = False
        self.detail = False
        self.page = "main"
        self.paused = False
        self.interval = 1.0
        self.tick_n = 0
        self.sample = None
        self.rows = []
        self.adapter_mem = {}
        self.sample_ms = 0
        self.ded_sum = 0
        self.sh_sum = 0
        self.bogus = 0
        self.bogus_ded = 0

    def tick(self):
        t0 = time.perf_counter()
        self.pdh.collect()
        s = self.gpu.sample()
        mem, eng, adp = {}, {}, {}
        for key, field in (("pmem_ded", "ded"), ("pmem_sh", "sh"), ("pmem_commit", "commit"),
                           ("pmem_local", "local"), ("pmem_nonlocal", "nonlocal")):
            for name, val in self.pdh.array(key):
                m = RX_PROC.match(name)
                if not m:
                    continue
                luid = "luid_" + m.group(2).lower()
                if luid != self.nv_luid:
                    continue
                pid = int(m.group(1))
                r = mem.setdefault(pid, {"ded": 0.0, "sh": 0.0, "commit": 0.0, "local": 0.0, "nonlocal": 0.0})
                r[field] += val
        for name, val in self.pdh.array("eng"):
            m = RX_PROC.match(name)
            if not m:
                continue
            luid = "luid_" + m.group(2).lower()
            if luid != self.nv_luid:
                continue
            pid = int(m.group(1))
            typ = eng_norm(m.group(5) or "?")
            r = eng.setdefault(pid, {})
            # Task Manager reports the busiest individual engine, not a sum of
            # parallel engines. Keep that definition for each type and GPU%.
            r[typ] = max(r.get(typ, 0.0), min(100.0, max(0.0, val)))
        for key, field in (("amem_ded", "ded"), ("amem_sh", "sh"), ("amem_commit", "commit")):
            for name, val in self.pdh.array(key):
                m = RX_ADPT.match(name)
                if not m:
                    continue
                r = adp.setdefault("luid_" + m.group(1).lower(), {"ded": 0.0, "sh": 0.0, "commit": 0.0})
                r[field] += val
        self.adapter_mem = adp
        adp_ded = (adp.get(self.nv_luid or "", {}).get("ded") or 0.0)
        limit = max(adp_ded * 1.05 + 64 * MiB, (s.get("mem_used") or 0) * 1.05 + 64 * MiB)
        self.bogus = 0
        self.bogus_ded = 0
        pids = set(mem) | set(eng) | set(s["compute_pids"]) | set(s["graphics_pids"]) | set(s["proc_util"])
        self.pcache.tick(sorted(pids, key=lambda p: -(mem.get(p, {}).get("local", 0.0) + mem.get(p, {}).get("ded", 0.0))))
        rows = []
        ded_sum = sh_sum = 0.0
        for pid in pids:
            e = self.pcache.get(pid, check_identity=False)
            missing = 0.0 if self.nv_luid else None
            m = mem.get(pid, dict.fromkeys(("ded", "sh", "commit", "local", "nonlocal"), missing))
            en = eng.get(pid, {})
            pu = s["proc_util"].get(pid)
            gpu_max = max(en.values()) if en else missing
            ded_bad = m["ded"] is not None and m["ded"] > limit
            bogus = m["local"] is not None and m["local"] > limit
            if bogus:
                self.bogus += 1
            else:
                ded_sum += m["local"] or 0.0
                if ded_bad:
                    self.bogus_ded += 1
            sh_sum += m["sh"] or 0.0
            rows.append({"pid": pid, "e": e, "ded": m["ded"], "sh": m["sh"], "commit": m["commit"], "eng": en,
                         "local": m["local"], "nonlocal": m["nonlocal"], "bogus": bogus, "ded_bad": ded_bad,
                         "gpu": gpu_max, "pu": pu, "cuda": pid in s["compute_pids"], "gfx": pid in s["graphics_pids"],
                         "nvml_mem": s["compute_pids"].get(pid) or s["graphics_pids"].get(pid)})
        self.ded_sum, self.sh_sum = (ded_sum, sh_sum) if self.nv_luid else (None, None)
        key = {"vram": lambda r: (r["bogus"], -(r["local"] or 0), -(r["ded"] or 0), -(r["gpu"] or 0)),
               "gpu": lambda r: (-(r["gpu"] or 0), -(r["local"] or 0)),
               "shared": lambda r: (-(r["sh"] or 0), -(r["local"] or 0)),
               "cpu": lambda r: (-(r["e"].get("cpu") or 0), -(r["local"] or 0)),
               "name": lambda r: ((r["e"].get("name") or "").lower(), r["pid"]), "pid": lambda r: r["pid"]}[self.sort]
        rows.sort(key=key)
        self.rows = rows
        self.sample = s
        self.tick_n += 1
        self.sample_ms = (time.perf_counter() - t0) * 1000


SORTS = ["vram", "gpu", "shared", "cpu", "name", "pid"]


# --------------------------------------------------------------------------------------- rendering
def render_header(st, s, state):
    gs = state.gpu.static
    left = Text()
    left.append(f" {APP} ", style="bold black on cyan")
    left.append(f" {gs['name']}", style="bold")
    left.append(f"  {gs.get('arch')} sm_{(gs.get('cc') or '').replace('.', '')}  {gs.get('cores')} cores  "
                f"driver {gs.get('driver')}  CUDA {gs.get('cuda')}  {gs.get('driver_model')}", style="dim")
    right = Text()
    right.append(datetime.datetime.now().strftime("%H:%M:%S"), style="bold")
    right.append(f"  tick {state.tick_n}  {state.sample_ms:.0f} ms  every {state.interval:.1f}s", style="dim")
    if state.paused:
        right.append("  PAUSED", style="bold yellow")
    right.append("  ADMIN" if IS_ADMIN else "  NOT ADMIN", style="bold green" if IS_ADMIN else "bold red")
    g = Table.grid(expand=True)
    g.add_column(ratio=3)
    g.add_column(ratio=2, justify="right")
    g.add_row(left, right)
    return g


def render_sensors(state):
    gs, s = state.gpu.static, state.sample
    na = s["nvapi"]
    # thermal / fans
    col1 = [("GPU temp", f"{s['temp']} C" if s['temp'] is not None else "-", temp_style(s['temp']))]
    if na["therm"]:
        labels = {0: "GPU (nvapi)", 1: "Core (nvapi)", 2: "Mem junction", 9: "Memory", 10: "Memory 2"}
        for idx, t in sorted(na["therm"].items()):
            if idx == 0 or (s["temp"] is not None and abs(t - s["temp"]) <= 1.5):
                continue
            col1.append((labels.get(idx, f"Thermal ch{idx}"), f"{t:.1f} C", temp_style(t)))
    for tgt, ctrl, cur, mn, mx in s.get("thermal_sensors", []):
        tname = {1: "GPU", 2: "Memory", 4: "Power supply", 8: "Board"}.get(tgt, f"target{tgt}")
        col1.append((f"NVML {tname}", f"{cur} C (lim {mx})", temp_style(cur)))
    if s["tlimit_margin"] is not None:
        col1.append(("T.Limit", f"{s['tlimit_margin']} C headroom", "green" if s['tlimit_margin'] > 10 else "yellow"))
    thr = [f"{k.replace('thr_', '')} {v}" for k, v in gs.items() if k.startswith("thr_") and v and k in ("thr_slowdown", "thr_shutdown", "thr_gpu_max", "thr_acoustic_curr")]
    if thr:
        col1.append(("Thresholds", ", ".join(thr), "dim"))
    rpms = {f["id"] - 1: f["rpm"] for f in na["fan_rpm"]} if na["fan_rpm"] else {}
    for i, f in enumerate(s["fans"]):
        txt = f"{f['pct']}%" if f["pct"] is not None else "-"
        if f["target"] is not None and f["target"] != f["pct"]:
            txt += f" (target {f['target']}%)"
        if i in rpms:
            txt += f"  {rpms[i]} rpm"
        elif i == 0 and s["fan_rpm_nvml"]:
            txt += f"  {s['fan_rpm_nvml']} rpm"
        if f["policy"] is not None:
            txt += "  auto" if f["policy"] == 0 else "  manual"
        col1.append((f"Fan {i + 1}", txt, "green" if (f["pct"] or 0) < 70 else "yellow"))
    if not s["fans"]:
        col1.append(("Fans", "none reported", "dim"))
    col1.append(("Fan range", f"{gs.get('fan_min')}-{gs.get('fan_max')}%", "dim"))
    # clocks
    col2 = []
    for key, label in (("gfx", "Graphics"), ("sm", "SM"), ("mem", "Memory"), ("video", "Video")):
        cur, mx = s.get(f"clk_{key}"), gs.get(f"clk_{key}_max")
        col2.append((label, f"{cur} / {mx} MHz" if cur is not None else "-", "" if cur else "dim"))
    if s["gpc_offset"] is not None or s["mem_offset"] is not None:
        col2.append(("OC offset", f"core {s['gpc_offset']:+} / mem {s['mem_offset']:+} MHz", "dim"))
    col2.append(("P-state", f"P{s['pstate']}" if s["pstate"] is not None else "-",
                 "green" if s["pstate"] == 0 else ""))
    rs = decode_reasons(s["reasons"])
    col2.append(("Limiter", rs, "dim" if rs in ("none", "GpuIdle", "-") else "yellow"))
    if na["volt_mv"]:
        col2.append(("Core volt", f"{na['volt_mv']:.0f} mV", ""))
    col2.append(("Adaptive", "on" if gs.get("adaptive_clock") else "off", "dim"))
    # power
    col3 = []
    pw = s["power_instant"] if s["power_instant"] is not None else s["power"]
    lim = s["power_enforced"] or s["power_limit"]
    frac = (pw / lim) if (pw and lim) else None
    col3.append(("Power", f"{(pw or 0) / 1000:.1f} W" + (f"  ({frac * 100:.0f}% of {lim / 1000:.0f} W)" if frac else ""),
                 pct_style(frac * 100 if frac else None)))
    if s["power_avg"] is not None:
        col3.append(("Power avg", f"{s['power_avg'] / 1000:.1f} W (driver 1s avg)", ""))
    if s["power_energy_avg"] is not None:
        col3.append(("Energy avg", f"{s['power_energy_avg']:.1f} W over last tick", "dim"))
    col3.append(("Limits", f"default {(gs.get('power_default') or 0) / 1000:.0f}  min {(gs.get('power_min') or 0) / 1000:.0f}  "
                           f"max {(gs.get('power_max') or 0) / 1000:.0f} W", "dim"))
    if s["energy_mj"] is not None:
        col3.append(("Energy", f"{s['energy_mj'] / 3.6e9:.3f} kWh since driver load", "dim"))
    if s["power_source"]:
        col3.append(("Source", s["power_source"], "dim"))
    v = s["viol"]
    if v:
        hot = {k: x for k, x in v.items() if x >= 0.5 and k in ("power", "thermal", "sync_boost", "board_limit", "reliability")}
        col3.append(("Throttled", ", ".join(f"{k} {x:.0f}%" for k, x in hot.items()) if hot else "0% of last tick",
                     "yellow" if hot else "dim"))
    # utilisation / pcie
    col4 = [("GPU util", pct(s["util_gpu"]), pct_style(s["util_gpu"])),
            ("Mem ctrl", pct(s["util_mem"]), pct_style(s["util_mem"]))]
    if na["dyn"].get("BUS") is not None:
        col4.append(("PCIe bus", pct(na["dyn"]["BUS"]), pct_style(na["dyn"]["BUS"])))
    col4.append(("Video", f"enc {pct(s['util_enc'])} dec {pct(s['util_dec'])}" +
                 (f" vid {pct(na['dyn']['VID'])}" if na["dyn"].get("VID") is not None else ""), ""))
    if s["util_jpg"] is not None or s["util_ofa"] is not None:
        col4.append(("JPG / OFA", f"{pct(s['util_jpg'])} / {pct(s['util_ofa'])}", "dim"))
    if s["enc_sessions"]:
        col4.append(("NVENC", f"{s['enc_sessions']} sessions {s['enc_fps']} fps {s['enc_latency']} us", ""))
    col4.append(("PCIe link", f"Gen{s['pcie_gen']} x{s['pcie_width']}  (max Gen{gs.get('pcie_gen_max')} x{gs.get('pcie_width_max')})",
                 "" if s["pcie_gen"] == gs.get("pcie_gen_max") else "yellow"))
    tx, rx = s["pcie_tx"], s["pcie_rx"]
    col4.append(("PCIe I/O", f"tx {hb((tx or 0) * 1024)}/s  rx {hb((rx or 0) * 1024)}/s", ""))
    if s["pcie_replay"]:
        col4.append(("PCIe replay", str(s["pcie_replay"]), "yellow"))
    col4.append(("BAR1", f"{hb(gs.get('bar1_total'))} aperture" + (" (ReBAR)" if (gs.get("bar1_total") or 0) >= 8 * 1024 ** 3 else ""), "dim"))
    g = Table.grid(expand=True, padding=(0, 2))
    for _ in range(4):
        g.add_column(ratio=1)
    g.add_row(kv_lines(col1), kv_lines(col2), kv_lines(col3), kv_lines(col4))
    return Panel(g, title="[bold]sensors[/]", title_align="left", box=box.ROUNDED, padding=(0, 1))


def render_memory(state, width):
    s = state.sample
    total, used, free, resv = s["mem_total"], s["mem_used"], s["mem_free"], s["mem_reserved"]
    adp = state.adapter_mem.get(state.nv_luid or "", {})
    t = Text()
    if total:
        w = max(20, min(60, width - 70))
        attributed = min(state.ded_sum or 0, used or 0)
        other = max(0.0, (used or 0) - attributed)
        t.append("VRAM ")
        t.append_text(bar(attributed / total, other / total, w))
        t.append(f"  {hb(used)} / {hb(total)}  ({(used or 0) / total * 100:.1f}%)   free {hb(free)}",
                 style=pct_style((used or 0) / total * 100))
        if resv:
            t.append(f"   reserved {hb(resv)}", style="dim")
        t.append("\n")
        t.append("     ")
        if state.ded_sum is None:
            t.append("process VRAM attribution unavailable   ", style="yellow")
        else:
            t.append(FULL, style="green")
            t.append(f" resident in processes {hb(attributed)}   ", style="")
        t.append(FULL, style="yellow")
        t.append(f" driver, reserved, paged or unattributed {hb(other)}", style="")
        if adp:
            t.append(f"   | WDDM adapter: dedicated {hb(adp['ded'])}  shared (sys RAM) {hb(adp['sh'])}  committed {hb(adp['commit'])}",
                     style="dim")
        t.append("\n")
        sh = state.sh_sum or 0
        sh_style = "bold red" if sh > 2 * 1024 ** 3 else ("yellow" if sh > 512 * MiB else "dim")
        t.append(f"     Shared (system RAM used by the GPU): {hb(state.sh_sum)} across processes",
                 style=sh_style)
        system = getattr(state, "system_snapshot", None)
        if system is None:
            vm = psutil.virtual_memory()
            system = {"ram_used": vm.used, "ram_total": vm.total, "ram_percent": vm.percent,
                      "cpu_percent": psutil.cpu_percent()}
        t.append(f"   | system RAM {hb(system.get('ram_used'))} / {hb(system.get('ram_total'))} "
                 f"({pct(system.get('ram_percent'))})  CPU {pct(system.get('cpu_percent'))}",
                 style="dim")
        if getattr(state, "bogus", 0):
            t.append(f"   | {state.bogus} row(s) marked bad*: Windows reports more memory than the GPU has, excluded",
                     style="red")
        if getattr(state, "bogus_ded", 0):
            t.append(f"   | {state.bogus_ded} row(s) with a broken Task Manager 'dedicated' counter (resident value used)",
                     style="yellow")
        t.append("\n     VRAM MiB = reported local usage per process.  Dedic. = Task Manager's number; shared surfaces can be counted in multiple processes.",
                 style="dim")
        others = [(state.luid_names.get(l, l), m) for l, m in state.adapter_mem.items() if l != state.nv_luid and (m["ded"] > MiB or m["sh"] > 64 * MiB)]
        if others:
            label = "other adapters" if state.nv_luid else "WDDM adapters (unmatched)"
            t.append(f"\n     {label}: " + "; ".join(f"{n}: ded {hb(m['ded'])} sh {hb(m['sh'])}" for n, m in others),
                     style="dim")
    else:
        t.append("NVML memory info unavailable", style="red")
    return Panel(t, title="[bold]memory[/]", title_align="left", box=box.ROUNDED, padding=(0, 1))


ENG_COLS = ["3D", "Compute", "Copy", "VDec", "VEnc"]


def render_procs(state, width, max_rows):
    rows = state.rows
    if not state.show_all:
        rows = [r for r in rows if (r["local"] or 0) >= MiB or (r["ded"] or 0) >= 16 * MiB or
                (r["gpu"] or 0) >= 0.5 or (r["sh"] or 0) >= 16 * MiB or
                (not state.nv_luid and (r["cuda"] or r["gfx"])) or
                (r["pu"] and r["pu"]["sm"] > 0)]
    wide = width >= 190
    tb = Table(box=box.SIMPLE_HEAD, expand=True, padding=(0, 1), pad_edge=False, header_style="bold",
               show_edge=False)
    tb.add_column("PID", justify="right", width=6, no_wrap=True)
    tb.add_column("Process", width=24 if wide else 20, no_wrap=True)
    tb.add_column("VRAM MiB", justify="right", width=9, no_wrap=True)
    if wide:
        tb.add_column("Dedic.", justify="right", width=7, no_wrap=True)
    tb.add_column("Shared", justify="right", width=7, no_wrap=True)
    tb.add_column("GPU%", justify="right", width=5, no_wrap=True)
    cols = ENG_COLS if wide else ["3D", "Compute", "Copy"]
    for c in cols:
        tb.add_column(c, justify="right", width=7 if c == "Compute" else 5, no_wrap=True)
    tb.add_column("SM%", justify="right", width=4, no_wrap=True)
    tb.add_column("Ctx", width=3, no_wrap=True)
    tb.add_column("CPU%", justify="right", width=5, no_wrap=True)
    tb.add_column("RAM", justify="right", width=8, no_wrap=True)
    if wide:
        tb.add_column("Up", justify="right", width=6, no_wrap=True)
    tb.add_column("Stack", width=22 if wide else 16, no_wrap=True)
    tb.add_column("What it is doing", ratio=1, no_wrap=not state.detail, overflow="ellipsis" if not state.detail else "fold")
    shown = 0
    for r in rows:
        if shown >= max_rows:
            break
        e = r["e"]
        name = e.get("name") or f"pid {r['pid']}"
        loc_mib = (r["local"] or 0) / MiB
        ded_mib = (r["ded"] or 0) / MiB
        loc_style = "bold" if loc_mib >= 1024 else ("" if loc_mib >= 64 else "dim")
        sh_mib = (r["sh"] or 0) / MiB
        sh_style = "bold red" if sh_mib >= 1024 else ("yellow" if sh_mib >= 256 else "dim")
        loc_cell = Text("bad*", style="red") if r["bogus"] else Text(mib(r["local"]), style=loc_style)
        if r["ded_bad"] or r["bogus"]:
            ded_cell = Text("bad*", style="red")
        else:
            ded_cell = Text(mib(r["ded"]), style="dim" if ded_mib <= loc_mib * 1.1 + 8 else "yellow")
        cells = [Text(str(r["pid"])), Text(name, style="bold" if loc_mib >= 1024 and not r["bogus"] else ""), loc_cell]
        if wide:
            cells.append(ded_cell)
        cells += [Text(mib(r["sh"]), style=sh_style),
                  Text("-" if r["gpu"] is None else f"{r['gpu']:.0f}", style=pct_style(r["gpu"]))]
        for c in cols:
            v = r["eng"].get(c)
            cells.append(Text(f"{v:.0f}" if v is not None and v >= 0.5 else ("0" if v is not None else "-"),
                              style=pct_style(v) if v else "dim"))
        pu = r["pu"]
        cells.append(Text(f"{pu['sm']}" if pu else "-", style=pct_style(pu["sm"]) if pu else "dim"))
        ctx = ("C" if r["cuda"] else "") + ("G" if r["gfx"] else "")
        cells.append(Text(ctx or "-", style="cyan" if "C" in ctx else "dim"))
        cpu = e.get("cpu")
        cells.append(Text(f"{cpu:.0f}" if cpu is not None else "-", style=pct_style(cpu) if cpu else "dim"))
        cells.append(Text(hb_short(e.get("rss")) if e.get("rss") else "-", style="dim"))
        if wide:
            cells.append(Text(dur(time.time() - e["created"]) if e.get("created") else "-", style="dim"))
        stack = e.get("stack")
        if stack is None:
            st_txt, st_style = "...", "dim"
        elif stack == ["?"]:
            st_txt, st_style = "(needs admin)", "dim"
        else:
            st_txt = ",".join(stack[:4]) if stack else "-"
            st_style = "cyan" if any(x in ("PyTorch-CUDA", "ggml-CUDA", "CUDA", "TensorRT", "ORT-CUDA", "cuDNN", "llama.cpp", "DirectML") for x in stack) else "dim"
        cells.append(Text(st_txt, style=st_style))
        what = describe(e, state.ai, state.detail)
        if r["bogus"]:
            what = (f"[Windows counter says {hb(r['local'])} resident, more than the GPU has: accounting bug, "
                    f"row excluded from the total]  ") + what
        elif r["ded_bad"]:
            what = f"[Task Manager 'dedicated' counter is broken for this process ({hb(r['ded'])}); resident value is fine]  " + what
        elif state.detail:
            what = f"[dedicated {hb(r['ded'])} nonlocal {hb(r['nonlocal'])} committed {hb(r['commit'])}]  " + what
        cells.append(Text(what))
        # The native text viewer uses this identity to attach actions to the exact
        # rendered row, including wrapped command lines. Console output is unchanged.
        tb.add_row(*cells, style=Style(meta={"gpuwatch_process": (r["pid"], e.get("created"))}))
        shown += 1
    hidden = len(rows) - shown
    title = f"[bold]processes on {state.gpu.static['name']}[/]  [dim]sorted by {state.sort}" + \
            ("  showing all" if state.show_all else "  (idle rows hidden, press a)") + \
            (f"  +{hidden} more rows (enlarge window)" if hidden > 0 else "") + "[/]"
    return Panel(tb, title=title, title_align="left", box=box.ROUNDED, padding=(0, 0))


def render_ai(state):
    ai = state.ai
    if not ai.ollama and not ai.lms:
        return None
    tb = Table(box=box.SIMPLE_HEAD, expand=True, padding=(0, 1), pad_edge=False, header_style="bold", show_edge=False)
    for c, j in (("Server", "left"), ("Model", "left"), ("Params", "right"), ("Quant", "left"), ("VRAM", "right"),
                 ("On GPU", "right"), ("Context", "right"), ("Note", "left")):
        tb.add_column(c, justify=j, no_wrap=True)
    for m in ai.ollama:
        det = m.get("details") or {}
        size, vram = m.get("size") or 0, m.get("size_vram") or 0
        on_gpu = f"{vram / size * 100:.0f}%" if size else "-"
        exp = m.get("expires_at")
        note = ""
        if exp:
            try:
                dt = datetime.datetime.fromisoformat(exp.replace("Z", "+00:00").split(".")[0] + ("+00:00" if "+" not in exp and "Z" in exp else ""))
                note = f"unloads in {dur((dt - datetime.datetime.now(dt.tzinfo)).total_seconds())}"
            except Exception:
                note = f"expires {exp[11:19]}"
        if size and vram < size:
            note += "  PARTIAL OFFLOAD TO CPU"
        tb.add_row(Text("Ollama"), Text(m.get("name", "?"), style="bold"), Text(det.get("parameter_size", "-")),
                   Text(det.get("quantization_level", "-")), Text(hb(vram)), Text(on_gpu, style="green" if on_gpu == "100%" else "yellow"),
                   Text(str(m.get("context_length", "-"))), Text(note, style="yellow" if "PARTIAL" in note else "dim"))
    for m in ai.lms:
        tb.add_row(Text("LM Studio"), Text(m.get("id", "?"), style="bold"), Text("-"), Text(m.get("quantization") or "-"),
                   Text("-"), Text("-"), Text(str(m.get("loaded_context_length") or m.get("max_context_length") or "-")),
                   Text(f"{m.get('type', '')} {m.get('arch', '')}", style="dim"))
    return Panel(tb, title="[bold]loaded models (local AI servers)[/]", title_align="left", box=box.ROUNDED, padding=(0, 0))


def render_footer(state):
    t = Text()
    t.append(" [1] GPUWatch  [2] CPUWatch  Tab switch  ", style="cyan")
    t.append(" q", style="bold cyan"); t.append(" quit  ")
    t.append("s", style="bold cyan"); t.append(f" sort ({state.sort})  ")
    t.append("a", style="bold cyan"); t.append(" all rows  ")
    t.append("c", style="bold cyan"); t.append(" detail  ")
    t.append("d", style="bold cyan"); t.append(" all sensors  ")
    t.append("p", style="bold cyan"); t.append(" pause  ")
    t.append("+/-", style="bold cyan"); t.append(" interval  ")
    t.append("h", style="bold cyan"); t.append(" replay  ")
    if getattr(state, "query", ""):
        t.append(f" {len(state.rows)}/{state.total} matching   ", style="yellow")
    ai = state.ai
    t.append(f"| Ollama {'v' + ai.ollama_version if ai.ollama_version else ('up' if ai.ollama_err is None else 'down')}, "
             f"LM Studio {'up' if ai.lms_err is None else 'down'}", style="dim")
    if state.pdh.err:
        t.append(f"  | PDH counters missing: {', '.join(state.pdh.err)}", style="red")
    if state.attribution_error:
        t.append(f"  | {state.attribution_error}", style="bold yellow")
    return t


def render_all_sensors(state):
    gs, s = state.gpu.static, state.sample
    na = s["nvapi"]
    left = Table(box=box.SIMPLE, expand=True, padding=(0, 1), show_header=True, header_style="bold")
    left.add_column("static", style="dim", no_wrap=True)
    left.add_column("value", no_wrap=True)
    for k, v in gs.items():
        if v is not None:
            left.add_row(k, Text(str(v)))
    for a in state.adapters:
        left.add_row("adapter", Text(f"{a['luid']}  {a['name']}  bus {a['bus']}" + ("  <- monitored" if a['luid'] == state.nv_luid else "")))
    right = Table(box=box.SIMPLE, expand=True, padding=(0, 1), show_header=True, header_style="bold")
    right.add_column("live", style="dim", no_wrap=True)
    right.add_column("value", no_wrap=True)
    skip = {"compute_pids", "graphics_pids", "proc_util", "nvapi", "t", "fans", "viol", "thermal_sensors"}
    for k, v in s.items():
        if k in skip or v is None:
            continue
        if k == "reasons":
            v = decode_reasons(v)
        right.add_row(k, Text(str(v)))
    for i, f in enumerate(s["fans"]):
        right.add_row(f"fan{i}", Text(str(f)))
    for k, v in s["viol"].items():
        right.add_row(f"violation_{k}", Text(f"{v:.2f}% of last tick"))
    for tgt, ctrl, cur, mn, mx in s.get("thermal_sensors", []):
        right.add_row(f"thermal target{tgt}", Text(f"ctrl {ctrl} cur {cur} min {mn} max {mx}"))
    for k, v in na.items():
        if v not in (None, [], {}):
            right.add_row(f"nvapi_{k}", Text(str(v)))
    right.add_row("cuda contexts", Text(str(len(s["compute_pids"]))))
    right.add_row("graphics contexts", Text(str(len(s["graphics_pids"]))))
    g = Table.grid(expand=True, padding=(0, 2))
    g.add_column(ratio=1)
    g.add_column(ratio=1)
    g.add_row(left, right)
    return Panel(g, title="[bold]all sensors (press d to return)[/]", title_align="left", box=box.ROUNDED)


def render(state, console):
    width, height = console.size.width, console.size.height
    parts = [render_header(state.gpu.static, state.sample, state)]
    if state.page == "sensors":
        parts.append(render_all_sensors(state))
        parts.append(render_footer(state))
        return Group(*parts)
    sensors = render_sensors(state)
    memory = render_memory(state, width)
    ai_panel = render_ai(state)
    # estimate lines used so the process table gets the rest
    used = 1
    used += max(len(str(c).split("\n")) for c in [""]) if False else 0
    sensor_lines = max(len(kv_lines([]).plain.split("\n")), 9) + 2
    used += sensor_lines + 5
    if ai_panel is not None:
        used += 4 + len(state.ai.ollama) + len(state.ai.lms)
    used += 1  # footer
    used += 4  # table frame + header
    max_rows = max(4, height - used)
    parts.append(sensors)
    parts.append(memory)
    parts.append(render_procs(state, width, max_rows))
    if ai_panel is not None:
        parts.append(ai_panel)
    parts.append(render_footer(state))
    return Group(*parts)


# --------------------------------------------------------------------------------------- main
def handle_key(ch, state):
    if ch in ("q", "Q", "\x1b", "\x03"):
        return False
    if ch == "s":
        state.sort = SORTS[(SORTS.index(state.sort) + 1) % len(SORTS)]
    elif ch == "a":
        state.show_all = not state.show_all
    elif ch == "c":
        state.detail = not state.detail
    elif ch == "d":
        state.page = "sensors" if state.page == "main" else "main"
    elif ch == "p":
        state.paused = not state.paused
    elif ch in ("+", "="):
        state.interval = min(10.0, state.interval + 0.5)
    elif ch == "-":
        state.interval = max(0.5, state.interval - 0.5)
    return True


def resolve_record_path(record_arg):
    if record_arg is None:
        return None
    if record_arg == "":
        return gpuwatch_history.default_record_path()
    return record_arg


def _print_cli_error(message, console=None):
    if console is not None and console.file is not sys.stdout:
        console.print(Text(message, style="red"))
    elif sys.stderr is not None:
        print(message, file=sys.stderr)
    elif console is not None:
        console.print(Text(message, style="red"))


def _locate_replay_entry(timeline, prev_entry):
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


class _TerminalReplay:
    """Interactive Instant Replay state for --console and --replay --console."""

    def __init__(self, detail=False):
        self.active = False
        self.zoom = "all"
        self.sort = "impact"
        self.detail = bool(detail)
        self.cursor = -1
        self.anchor = None
        self.timeline = []
        self.frame = None
        self.diff = None
        self.status_note = ""

    def enter(self, coordinator):
        self.active = True
        self.anchor = None
        self.status_note = "Viewing saved clip (read-only)" if getattr(coordinator, "replay_only", False) else ""
        self.refresh(coordinator, jump_to_newest=True)

    def exit(self):
        self.active = False
        self.status_note = ""

    def _load(self, coordinator):
        recorder = getattr(coordinator, "recorder", None)
        if recorder is None or not self.timeline or self.cursor < 0 or self.cursor >= len(self.timeline):
            self.frame = None
            self.diff = None
            return
        cur = self.timeline[self.cursor]
        self.frame = recorder.get_frame(cur["id"], tier=cur["tier"], tab=cur["tab"])
        if self.anchor is not None and 0 <= self.anchor < len(self.timeline):
            before_entry = self.timeline[self.anchor]
        else:
            before_entry = gpuwatch_history.find_baseline_entry(self.timeline, self.cursor, window_seconds=10.0)
        if before_entry is not None:
            if (before_entry.get("id"), before_entry.get("tier"), before_entry.get("tab")) == (
                cur.get("id"), cur.get("tier"), cur.get("tab")
            ):
                before_frame = self.frame
            else:
                before_frame = recorder.get_frame(
                    before_entry["id"], tier=before_entry["tier"], tab=before_entry["tab"]
                )
            self.diff = _diff_frames_for_recorder(recorder, before_frame, self.frame)
        else:
            self.diff = None

    def refresh(self, coordinator, *, jump_to_newest=False):
        recorder = getattr(coordinator, "recorder", None)
        if recorder is None:
            self.timeline = []
            self.cursor = -1
            self.anchor = None
            self.frame = None
            self.diff = None
            return
        prev_entry = self.timeline[self.cursor] if 0 <= self.cursor < len(self.timeline) else None
        prev_anchor = (self.timeline[self.anchor]
                       if self.anchor is not None and 0 <= self.anchor < len(self.timeline)
                       else None)
        new_tl = recorder.timeline(zoom=self.zoom)
        self.timeline = new_tl
        if not new_tl:
            self.cursor = -1
            self.anchor = None
            self.frame = None
            self.diff = None
            return
        if jump_to_newest or prev_entry is None:
            self.cursor = len(new_tl) - 1
            if jump_to_newest:
                self.anchor = None
            self._load(coordinator)
            return
        new_cursor = _locate_replay_entry(new_tl, prev_entry)
        new_anchor = _locate_replay_entry(new_tl, prev_anchor) if prev_anchor is not None else None
        if new_anchor is not None and new_anchor < 0:
            new_anchor = None
        same_cur = (
            self.frame is not None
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
        self.cursor = new_cursor
        self.anchor = new_anchor
        if not (same_cur and same_anchor):
            self._load(coordinator)

    def seek(self, coordinator, index, *, keep_note=False):
        if not self.timeline:
            return
        self.cursor = max(0, min(len(self.timeline) - 1, int(index)))
        if not keep_note:
            self.status_note = ""
        self._load(coordinator)

    def step(self, coordinator, delta):
        if not self.timeline:
            return
        base = self.cursor if self.cursor >= 0 else len(self.timeline) - 1
        self.seek(coordinator, base + delta)

    def jump_spike(self, coordinator, direction):
        recorder = getattr(coordinator, "recorder", None)
        if recorder is not None:
            self.refresh(coordinator, jump_to_newest=False)
            spikes = recorder.find_spikes(zoom=self.zoom)
        else:
            spikes = [idx for idx, item in enumerate(self.timeline)
                      if (item.get("spike_score") or 0.0) >= 1.0]
        spikes = [idx for idx in spikes if 0 <= idx < len(self.timeline)]
        if not spikes:
            self.status_note = "No spikes recorded yet"
            return
        if direction < 0:
            earlier = [idx for idx in spikes if idx < self.cursor]
            target = earlier[-1] if earlier else spikes[-1]
        else:
            later = [idx for idx in spikes if idx > self.cursor]
            target = later[0] if later else spikes[0]
        pos = spikes.index(target) + 1
        self.status_note = f"Spike {pos}/{len(spikes)}"
        self.seek(coordinator, target, keep_note=True)

    def toggle_anchor(self, coordinator):
        if not self.timeline or self.cursor < 0 or self.cursor >= len(self.timeline):
            return
        if self.anchor == self.cursor:
            self.anchor = None
            self.status_note = "Anchor cleared"
        else:
            self.anchor = self.cursor
            self.status_note = "Anchor pinned"
        self._load(coordinator)

    def clear_anchor(self, coordinator):
        self.anchor = None
        self.status_note = "Anchor cleared"
        self._load(coordinator)

    def toggle_zoom(self, coordinator):
        self.zoom = "high_res" if self.zoom == "all" else "all"
        self.status_note = f"Zoom: {'30m 1s' if self.zoom == 'high_res' else 'ALL 6h'}"
        self.refresh(coordinator, jump_to_newest=False)

    def cycle_sort(self):
        sorts = gpuwatch_replay_render.REPLAY_SORTS
        cur = self.sort if self.sort in sorts else sorts[0]
        self.sort = sorts[(sorts.index(cur) + 1) % len(sorts)]

    def export_clip(self, coordinator, dest_dir=None):
        recorder = getattr(coordinator, "recorder", None)
        if recorder is None:
            self.status_note = "No flight recorder available"
            return
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        filename = f"gpuwatch-clip-{stamp}.sqlite"
        candidates = [Path(dest_dir) / filename] if dest_dir else [
            Path.cwd() / filename,
            gpuwatch_history.default_record_path().parent / filename,
        ]
        last_err = None
        for dest in candidates:
            try:
                info = recorder.export_clip(dest)
                total_frames = int(info.get("frames", 0)) + int(info.get("rollups", 0))
                size_mib = info.get("bytes", 0) / (1024 * 1024)
                self.status_note = f"Exported clip ({total_frames} frames, {size_mib:.2f} MiB) -> {info.get('path', dest)}"
                return
            except Exception as exc:
                last_err = exc
        self.status_note = f"Export failed: {last_err}"

    def view_state(self, coordinator):
        stats_fn = getattr(coordinator, "history_stats", None)
        stats = stats_fn() if callable(stats_fn) else {}
        if not isinstance(stats, dict):
            stats = {}
        latest = coordinator.latest() if hasattr(coordinator, "latest") else None
        live_ts = None
        if not getattr(coordinator, "replay_only", False) and isinstance(latest, dict) and latest.get("timestamp") is not None:
            live_ts = latest["timestamp"]
        elif stats.get("newest_ts") is not None:
            live_ts = stats["newest_ts"]
        return gpuwatch_replay_render.ReplayViewState(
            frame=self.frame,
            diff=self.diff,
            timeline=list(self.timeline),
            cursor=self.cursor,
            anchor=self.anchor,
            stats=stats,
            zoom=self.zoom,
            sort=self.sort,
            detail=self.detail,
            live_ts=live_ts,
            recording_active=(not getattr(coordinator, "replay_only", False)) and (not getattr(coordinator, "paused", False)),
            status_note=self.status_note,
        )


def _terminal_key(ch, coordinator, views, replay=None):
    if ch == "\x1b" and replay is not None and replay.active and not getattr(coordinator, "replay_only", False):
        replay.exit()
        return True
    if ch in ("q", "Q", "\x1b", "\x03"):
        return False
    if replay is not None:
        if ch in ("h", "H"):
            if replay.active:
                if getattr(coordinator, "replay_only", False):
                    replay.status_note = "Viewing saved clip (read-only)"
                else:
                    replay.exit()
            else:
                replay.enter(coordinator)
            return True
        if replay.active:
            if ch in ("1", "2", "\t", "backtab"):
                if getattr(coordinator, "replay_only", False):
                    replay.status_note = "Viewing saved clip (read-only)"
                    return True
                replay.exit()
                tab = coordinator.active
                new = {"1": "gpu", "2": "cpu"}.get(ch, "cpu" if tab == "gpu" else "gpu")
                coordinator.set_raw(views[new].raw)
                coordinator.select_tab(new)
            elif ch == "left":
                replay.step(coordinator, -1)
            elif ch == "right":
                replay.step(coordinator, 1)
            elif ch in ("shift-left", "<"):
                replay.step(coordinator, -10)
            elif ch in ("shift-right", ">"):
                replay.step(coordinator, 10)
            elif ch == "home":
                replay.seek(coordinator, 0)
            elif ch == "end":
                replay.seek(coordinator, len(replay.timeline) - 1)
            elif ch == "[":
                replay.jump_spike(coordinator, -1)
            elif ch == "]":
                replay.jump_spike(coordinator, 1)
            elif ch == "m":
                replay.toggle_anchor(coordinator)
            elif ch == "M":
                replay.clear_anchor(coordinator)
            elif ch in ("z", "Z"):
                replay.toggle_zoom(coordinator)
            elif ch in ("s", "S"):
                replay.cycle_sort()
            elif ch in ("c", "C"):
                replay.detail = not replay.detail
            elif ch in ("e", "E"):
                replay.export_clip(coordinator)
            elif ch == "p":
                if getattr(coordinator, "replay_only", False):
                    replay.status_note = "Viewing saved clip (read-only)"
                else:
                    coordinator.set_paused(not coordinator.paused)
            return True
    tab = coordinator.active
    view = views[tab]
    if ch in ("1", "2", "\t", "backtab"):
        new = {"1": "gpu", "2": "cpu"}.get(ch, "cpu" if tab == "gpu" else "gpu")
        coordinator.set_raw(views[new].raw)
        coordinator.select_tab(new)
    elif ch == "r":
        coordinator.retry()
    elif ch == "s":
        sorts = SORTS if tab == "gpu" else cpuwatch.SORTS
        view.sort = sorts[(sorts.index(view.sort) + 1) % len(sorts)]
    elif ch == "a":
        view.show_all = not view.show_all
    elif ch == "c":
        view.detail = not view.detail
    elif ch == "d":
        view.raw = not view.raw
        coordinator.set_raw(view.raw)
    elif ch == "p":
        coordinator.set_paused(not coordinator.paused)
    elif ch in ("+", "=", "-"):
        delta = -0.5 if ch == "-" else 0.5
        coordinator.set_interval(max(0.5, min(10, coordinator.interval + delta)))
    return True


def _terminal_frame(packet, view, coordinator, console):
    if not packet:
        reason = coordinator.errors.get(coordinator.active)
        if reason and coordinator.active == "gpu":
            return cpuwatch_render.unavailable(reason)
        return Text(reason or ("Paused [p] to resume" if coordinator.paused else "Starting sensors..."))
    if packet["tab"] == "cpu":
        state = cpuwatch.CpuState(packet, view.sort, view.show_all, view.detail, view.raw,
                                  coordinator.interval, coordinator.paused)
        return cpuwatch_render.render(state, console.width, console.height)
    state = make_state(packet, view.sort, view.show_all, view.detail, coordinator.interval, coordinator.paused)
    state.page = "sensors" if view.raw else "main"
    return render(state, console)


_EXT_KEYS = {
    "\x0f": "backtab",
    "\x4b": "left",
    "\x4d": "right",
    "\x47": "home",
    "\x4f": "end",
    "\x73": "shift-left",
    "\x74": "shift-right",
}


def _read_key():
    import msvcrt
    if msvcrt.kbhit():
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            return _EXT_KEYS.get(msvcrt.getwch())
        return ch


def run_replay_plain(replay_path, console, width=0):
    """Inspect a saved Flight Recorder clip or WAL and print a plain Rich summary."""
    try:
        recorder = gpuwatch_history.FlightRecorder.open_readonly(replay_path)
    except Exception as exc:
        _print_cli_error(f"Could not open replay clip: {exc}", console)
        return 1
    with recorder:
        stats = recorder.stats()
        timeline = recorder.timeline(zoom="all")
        spikes = recorder.find_spikes(zoom="all")
        ranked_spikes = sorted(
            spikes,
            key=lambda idx: (-(timeline[idx].get("spike_score") or 0.0), timeline[idx]["ts"]),
        )[:5]
        diff_indices = ranked_spikes if ranked_spikes else ([len(timeline) - 1] if len(timeline) >= 2 else [])
        top_diffs = []
        for idx in diff_indices:
            after_entry = timeline[idx]
            after_frame = recorder.get_frame(after_entry["id"], tier=after_entry["tier"], tab=after_entry["tab"])
            before_entry = gpuwatch_history.find_baseline_entry(timeline, idx, window_seconds=10.0)
            before_frame = (
                recorder.get_frame(before_entry["id"], tier=before_entry["tier"], tab=before_entry["tab"])
                if before_entry is not None
                else None
            )
            top_diffs.append(_diff_frames_for_recorder(recorder, before_frame, after_frame))
        eff_width = width or console.width or 160
        summary = gpuwatch_replay_render.render_plain_summary(stats, timeline, spikes, top_diffs, width=eff_width)
        console.print(summary)
    return 0


def run_terminal(args, console, backend):
    replay_path = getattr(args, "replay", None)
    if replay_path and args.plain:
        return run_replay_plain(replay_path, console, getattr(args, "width", 0))
    record_path = resolve_record_path(getattr(args, "record", None))
    high_res_seconds = getattr(args, "history_minutes", 30.0) * 60.0
    rollup_seconds = getattr(args, "rollup_hours", 6.0) * 3600.0
    views = {name: View(sort, args.all, args.detail) for name, sort in (("cpu", "cpu"), ("gpu", "vram"))}
    try:
        coordinator = DashboardCoordinator(
            backend, args.gpu, args.interval, args.tab, fallback=True,
            record_path=record_path,
            high_res_seconds=high_res_seconds,
            rollup_seconds=rollup_seconds,
            replay_path=replay_path,
        )
    except Exception as exc:
        _print_cli_error(f"Could not open replay clip: {exc}", console)
        return 1
    replay = _TerminalReplay(detail=args.detail)
    live = None
    count = 0
    reported = None
    try:
        if not args.plain:
            live = Live(console=console, screen=True, auto_refresh=False, redirect_stderr=False)
            live.start()
        if coordinator.replay_only:
            replay.enter(coordinator)
            frame = gpuwatch_replay_render.render_replay(
                replay.view_state(coordinator), console.width, console.height, desktop=False
            )
            if live is not None:
                live.update(frame, refresh=True)
            else:
                console.print(frame)
        while True:
            changed = False
            if live is not None:
                ch = _read_key()
                if ch:
                    if not _terminal_key(ch, coordinator, views, replay):
                        break
                    changed = True
            packet = coordinator.poll()
            if packet and packet.get("fatal"):
                if not replay.active:
                    if args.plain or coordinator.active == "cpu":
                        console.print(Text(packet["error"], "red"))
                        return 1
                    changed = True
                packet = None
            if packet and replay.active:
                replay.refresh(coordinator, jump_to_newest=False)
            if packet or changed:
                if replay.active:
                    frame = gpuwatch_replay_render.render_replay(
                        replay.view_state(coordinator), console.width, console.height, desktop=False
                    )
                else:
                    frame = _terminal_frame(coordinator.latest(), views[coordinator.active], coordinator, console)
                if live is not None:
                    live.update(frame, refresh=True)
                else:
                    failure = coordinator.errors.get("gpu")
                    if failure and reported != failure:
                        console.print(Text(f"NVIDIA monitoring unavailable: {failure} | Using CPUWatch"))
                        reported = failure
                    console.print(frame)
                if packet:
                    count += 1
                    if args.ticks and count >= args.ticks:
                        break
            time.sleep(0.025)
    except KeyboardInterrupt:
        pass
    finally:
        if live is not None:
            live.stop()
        coordinator.close()
    return 0


def main():
    ap = argparse.ArgumentParser(description="Windows CPUWatch and NVIDIA GPUWatch process monitor")
    ap.add_argument("--tab", choices=("auto", "gpu", "cpu"), default="auto")
    ap.add_argument("--interval", type=float, default=1.0)
    ap.add_argument("--gpu", type=int, default=0, help="NVML device index")
    ap.add_argument("--plain", action="store_true", help="print frames instead of live screen (for logging/testing)")
    ap.add_argument("--console", action="store_true", help="use the original live terminal interface")
    ap.add_argument("--ticks", type=int, default=0, help="exit after N ticks (0 = forever)")
    ap.add_argument("--all", action="store_true", help="show idle rows too")
    ap.add_argument("--detail", action="store_true", help="start in detail mode")
    ap.add_argument("--width", type=int, default=0)
    ap.add_argument("--height", type=int, default=0)
    ap.add_argument("--record", nargs="?", const="", default=None,
                    help="Record rolling crash-survival SQLite WAL (optional path)")
    ap.add_argument("--replay", default=None,
                    help="Open a saved .sqlite Flight Recorder clip or WAL in Instant Replay")
    ap.add_argument("--history-minutes", type=float, default=30.0,
                    help="High-res 1s replay retention in minutes (default 30)")
    ap.add_argument("--rollup-hours", type=float, default=6.0,
                    help="Coarse 10s rollup retention in hours (default 6)")
    a = ap.parse_args()
    if not math.isfinite(a.interval) or a.interval <= 0:
        ap.error("--interval must be a finite positive number")
    if min(a.ticks, a.width, a.height) < 0:
        ap.error("--ticks, --width and --height must be nonnegative")
    if not math.isfinite(a.history_minutes) or a.history_minutes <= 0:
        ap.error("--history-minutes must be a finite positive number")
    if not math.isfinite(a.rollup_hours) or a.rollup_hours < 0:
        ap.error("--rollup-hours must be a finite nonnegative number")
    # An embedding host can load this file with spec_from_file_location
    # without adding it to sys.modules. Honor its injected backend as well.
    backend = sys.modules.get(__name__) or SimpleNamespace(**globals())
    if not a.plain and not a.console:
        from gpuwatch_gui import run_gui
        return run_gui(a, backend)
    # The windowed standalone build can still attach to a calling terminal, or
    # create one when --console / --plain is explicitly requested.
    restore_redirected_output()
    if sys.stdout is None:
        kernel = ctypes.windll.kernel32
        if not kernel.AttachConsole(-1):
            kernel.AllocConsole()
        sys.stdout = open("CONOUT$", "w", encoding="utf-8", buffering=1)
        sys.stderr = open("CONOUT$", "w", encoding="utf-8", buffering=1)
        sys.stdin = open("CONIN$", "r", encoding="utf-8")
    _try(lambda: ctypes.windll.kernel32.SetConsoleTitleW(f"{APP} - GPUWatch / CPUWatch"))
    _try(lambda: ctypes.windll.kernel32.SetConsoleOutputCP(65001))
    for stream in (sys.stdout, sys.stderr):
        _try(lambda: stream.reconfigure(encoding="utf-8", errors="replace"))
    enable_console_vt()
    console = Console(width=a.width or None, height=a.height or None, color_system=None if a.plain else "auto")
    return run_terminal(a, console, backend)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        import traceback
        if sys.stderr is None:
            _try(lambda: ctypes.windll.user32.MessageBoxW(None, traceback.format_exc(), "gpuwatch could not start", 0x10))
        else:
            traceback.print_exc()
        sys.exit(1)
