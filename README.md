# gpuwatch

A Windows 10/11 x64 process monitor with two live views. Run `gpuwatch.exe`. The one-file
build asks for administrator access so it can inspect elevated processes. You can also run
`python gpuwatch.py` from source without elevation. Some rows and controls will be restricted.

**GPUWatch** opens first when the selected NVIDIA GPU and driver are available.
**CPUWatch** works on Intel and AMD systems with or without NVIDIA. If detection fails, startup
switches to CPUWatch. Select GPUWatch to read the error and press `r` to retry. Intel and AMD
integrated graphics do not supply NVIDIA counters.

The desktop shows every row by default. Maximize for more columns, or scroll horizontally.
Each tab remembers sorting, filter text, detail, raw sensors, idle rows, scroll position and
selection. Pause and refresh interval apply to both. Only the visible tab runs full sampling.
On CPUWatch a separate NVIDIA reader checks utilization, VRAM, temperature and power every
2.5 seconds. GPU process counters, GPU library scanning and local AI polling stop.

## Controls

| Key | Action |
|---|---|
| `1` / `2` | Select GPUWatch / CPUWatch |
| `Tab` / `Shift+Tab` | Switch tabs |
| `/` | Focus the desktop filter. Enter keeps it, Escape clears it. |
| `s` | Cycle CPU, RAM, I/O, threads, handles, name, PID on CPUWatch. On GPUWatch cycle VRAM, GPU, shared, CPU, name, PID. |
| `a` | Include or hide idle rows |
| `c` | Expand process descriptions and metadata |
| `d` | Append raw sensors on the desktop or switch to the sensor page in the terminal |
| `p` | Pause or resume sampling |
| `+` / `-` | Increase / decrease the interval by half a second |
| `r` | Retry the current failed session |
| `h` | Toggle Instant Replay (read-only flight recorder scrubbing) |
| `q` / `Esc` | Quit when the filter is unfocused |

Search checks PID, name, path, command line, runtime labels, service names and descriptions
in the last sample. It also works while paused. Some fields need permission or a few seconds
of background lookup. Automatic descriptions redact recognizable sensitive arguments.
Treat output as private. Redaction cannot detect every secret.

Double-click a row for **Process details**. The window shows the full command, working directory,
account, CPU and memory, affinity, priority, EcoQoS, application family, parent chain,
TCP listeners and established connections, UDP bindings, runtime libraries and GPU counters
when available. Right-click to copy the full command, select the executable in Explorer,
set priority, toggle EcoQoS or end a process or application.

- High priority requires confirmation. Realtime is unavailable. EcoQoS changes the execution
  speed policy only. Windows may manage it automatically or deny changes.
- End process affects one row. End application follows parents with the same executable path,
  captures the root and children, then asks for confirmation. Unsaved work can be lost.
- Actions verify creation time again before making changes. Windows critical processes,
  the monitor and its one-file launcher are protected. A process may exit or become inaccessible
  after the menu opens. Check the reported result for skipped or pending targets.

## CPUWatch

The header reports core and thread counts, socket and NUMA counts, L3 capacity and sharing
domains. Windows efficiency classes identify Intel P and E cores when confirmed. Otherwise
the strip groups processors by shared L3 masks or processor group. Each cell shows logical
index and busy percentage. Wide cells add measured GHz. P in a cell means parked. A hyphen
means the reading is unavailable.

- **CPU & clocks** shows utility relative to nominal performance, busy time, user and kernel
  time, DPC and interrupt time, measured frequency and the active power plan. Utility and
  performance can exceed 100%. DPC and interrupt time overlap kernel time. A requested clock
  or registry frequency cannot stand in for a missing Actual Frequency reading. ACPI max is
  the hottest reported ACPI zone. CPU package temperature stays unavailable without a verified source.
- **Scheduler & kernel** shows context switches, calls, interrupts and queued DPCs per second,
  the instantaneous ready queue, process/thread/handle counts, uptime, hypervisor and VBS.
  A hidden one-time CIM query supplies virtualization status where permitted.
- **Memory & commit** separates physical RAM, commit, kernel pools and pagefile use. The RAM
  bar separates in-use, standby, modified and free pages. Available RAM already includes standby
  and free pages. If those readings disagree, the bar shows used and available instead.
- **Disk & network** shows physical disk throughput, IOPS, queue depth, latency weighted by
  operation count, and activity of the busiest disk. Network totals use active physical
  interfaces identified by LUID. Link is the fastest active receive link. If Windows interface
  data fails, the psutil fallback labels its interface selection as estimated.

| Column | Meaning |
|---|---|
| CPU%, Krn% | Share of total machine capacity, including kernel time and kernel time alone. One busy thread on 16 logical processors uses 6.25%. Details also show core-equivalent CPU. |
| Mem, WS, Commit | Private working set, full working set including shared pages, and private committed bytes. RAM sort uses Mem. |
| Thr, Hnd | Threads and handles |
| I/O/s, Read/s, Write/s | Process transfer rates including file, device and network traffic. I/O/s sums reads and writes. These are distinct from physical disk throughput. |
| Faults, Hard/s | Cumulative page faults and hard faults per second in wide detail mode |
| Prio/E, Up | Priority class, +E for enabled EcoQoS, and process age |
| Stack, What it is doing | Runtime, service and library evidence, plus a command summary. Library checks focus on high-impact processes. |

Process sizes use binary units (K, M, G, T). New processes need two samples for rates.
The native x64 process reader checks its layout against the current process before use.
If validation fails, CPUWatch uses psutil and shows a hyphen for unsupported fields. Press `d`
to see the data source, topology, CPU sets, power information, memory structures, pagefiles,
all disk and network instances, and formatted and raw PDH values with status codes.

## GPUWatch

The header identifies the GPU, architecture, driver, CUDA driver version, WDDM/TCC mode,
tick time and elevation. The sensors panel has four columns.

- **Thermal** includes GPU temperature, memory junction (NVAPI channel 2), NVML thermal sensors, T.Limit headroom
  (Ada/Blackwell throttle margin), slowdown/shutdown thresholds, fan percent, target percent, RPM, control policy.
- **Clocks** includes graphics, SM, memory, video, current/max, P-state, the active clock limiter ("Reliability" and
  "GpuIdle" are normal at idle), core voltage, adaptive clocking.
- **Power** includes instant draw, driver 1 s average, energy-derived average, limits, kWh since driver load, power source,
  percentage of the last tick spent throttled by power/thermal/board/reliability.
- **Utilisation and PCIe** includes GPU, memory controller, PCIe bus, NVENC/NVDEC/JPEG/OFA, encoder sessions, PCIe link
  generation and width versus max, PCIe throughput, replay counter, BAR1 aperture.

The memory panel shows the VRAM bar (green = resident in processes, yellow = driver/reserved/paged/unattributed), the WDDM
adapter totals, total shared memory (system RAM used by the GPU, which can be intentional use or spill-over),
system RAM and CPU, other adapters, and a count of rows with broken Windows counters.

Process counters are used only when the selected NVIDIA GPU has a unique PCI bus/device match to a Windows adapter.
If that mapping fails or is ambiguous, a warning appears and process memory and engine values show a hyphen. Device sensors
and the NVML process lists remain available. Counters from other adapters are never included in the NVIDIA process table.

The process table sorts by resident VRAM by default.

| Column | Meaning |
|---|---|
| VRAM MiB | Reported local GPU memory usage for that process (`GPU Process Memory\Local Usage`). The device total is shown separately. |
| Dedic. | Task Manager's "Dedicated GPU memory". Shared surfaces may be counted in multiple processes. Yellow indicates a value above local usage. |
| Shared | System RAM the process is using as GPU memory. Yellow over 256 MiB, red over 1 GiB. This alone does not prove VRAM exhaustion or model offloading. |
| GPU% | Highest individual engine utilisation for the process (Task Manager's definition), never a sum of parallel engines. |
| 3D, Compute, Copy, VDec, VEnc | Highest individual engine utilisation within each type. CUDA work shows under Compute, DirectML/Vulkan under 3D or Compute, model loading under Copy. |
| SM% | NVML's own per-process SM utilisation sample (updates roughly once per second). |
| Ctx | C = holds a CUDA context, G = holds a graphics context. |
| CPU%, RAM, Up | Normalised CPU, working set, process uptime. |
| Stack | GPU libraries loaded in the process, including PyTorch-CUDA, cuDNN, TensorRT, ggml-CUDA, llama.cpp, ONNX-RT, DirectML, Vulkan, D3D12 and so on. Needs admin for elevated processes. |
| What it is doing | Roles derived from the command line include Ollama server/runner with the loaded model, llama.cpp args (model, ctx, ngl), LM Studio role, Python script and module with venv and cwd, Chromium process type, known system processes. Press c for more metadata or double-click for the full command. |

Windows sometimes reports impossible counter values. GPUWatch marks those cells as `bad*`.
A broken resident counter excludes that row from the VRAM total. A broken dedicated counter
alone leaves the valid resident bytes in the total.

The loaded models panel shows models reported by Ollama and LM Studio, parameter count,
quantization, VRAM, GPU offload share, context length and the unload timer when available.

## Instant Replay & Flight Recorder

GPUWatch keeps a rolling in-memory SQLite Flight Recorder (`:memory:`, zero disk I/O by default)
covering both GPUWatch and CPUWatch telemetry. Press `h` or click `[h] Replay` at any time to
scrub backwards without interrupting background live capture.

- **Two-tier retention:** 30 minutes of 1-second high-resolution frames (`--history-minutes`,
  keyframe + delta process compression) plus 6 hours of 10-second rollups (`--rollup-hours`),
  bounded to a fixed storage ceiling.
- **Spike detection & diffing:** Frames with elevated CPU, ready queue, disk latency/throughput,
  hard page faults, RAM, VRAM, or GPU copy/util surges are marked on the timeline sparkline.
  Each scrubbed frame is diffed against a baseline roughly 10 seconds earlier (or a pinned anchor)
  to highlight sensor deltas, spawned/exited processes, and biggest process changes.
- **Read-only historical safety:** Historical rows never expose live process mutations (`End`,
  `Set priority`, `EcoQoS`, `Open file location`). Double-click any historical row for an
  **Archived Process Snapshot** popup, or right-click to inspect archived details or copy its
  command line.

| Replay Key | Action |
|---|---|
| `h` | Enter or exit Instant Replay (stays read-only in `--replay` clip mode) |
| `Left` / `Right` | Step backward / forward 1 frame |
| `Shift+Left` / `Shift+Right` | Jump backward / forward 10 frames |
| `Home` / `End` | Jump to oldest / newest recorded frame |
| `[` / `]` | Jump to previous / next detected spike |
| `m` / `M` | Pin or toggle diff anchor at playhead (`M` clears anchor) |
| `z` | Toggle timeline zoom between `30m 1s` high-res and `ALL 6h` |
| `s` / `c` | Cycle replay process sort (`impact`, `cpu`, `ram`, `vram`, `io`, `handles`, `name`, `pid`) / toggle detail |
| `/` | Filter historical processes and biggest changes live |
| `e` | Export a self-contained `.sqlite` clip atomically |

## Command line

```text
gpuwatch.exe --tab auto
gpuwatch.exe --tab cpu --interval 0.5
gpuwatch.exe --tab gpu --gpu 1
gpuwatch.exe --console --tab cpu --all --detail
gpuwatch.exe --plain --tab cpu --ticks 3 --width 200
gpuwatch.exe --plain --tab gpu --ticks 2 --width 200 --height 80
gpuwatch.exe --record
gpuwatch.exe --record C:\temp\session.sqlite --history-minutes 60 --rollup-hours 12
gpuwatch.exe --replay C:\temp\session.sqlite
gpuwatch.exe --replay C:\temp\session.sqlite --console
gpuwatch.exe --replay C:\temp\session.sqlite --plain --width 195
```

The default is the desktop window. `--tab` accepts `auto` (default), `gpu` or `cpu`.
`--gpu` selects the zero-based NVIDIA device for both tabs. `--interval` takes positive
finite seconds and defaults to 1. `--console` opens the interactive terminal, with the same
tab and replay keys. `--plain` prints consecutive UTF-8 frames without keyboard prompts.
`--ticks N` stops after N displayed samples. Zero means continuous monitoring.

`--record [PATH]` enables a rolling crash-survival SQLite WAL file (defaulting to
`%LOCALAPPDATA%\gpuwatch\flight-recorder.sqlite` when no path is given). `--history-minutes`
and `--rollup-hours` tune the 1-second and 10-second retention windows. `--replay PATH` opens
a saved `.sqlite` clip or WAL read-only in the desktop window, interactive `--console`, or
forensic `--plain` summary mode.

Terminal views hide idle rows unless `--all` is set. `--detail` starts in expanded mode.
`--width` and `--height` override terminal dimensions in characters and lines. Increase height
to include more rows in plain output. The desktop uses at least 190 columns (260 in detail)
unless a width is supplied.

## Sources

- NVML via nvidia-ml-py supplies device sensors and the CUDA/graphics process lists. Under WDDM NVML cannot report
  per-process memory, so that comes from the perf counters.
- PDH perf counters `GPU Process Memory`, `GPU Engine`, `GPU Adapter Memory` supply the same data Task Manager uses.
  The adapter LUID is matched to the NVIDIA card through D3DKMT by PCI bus, so the iGPU and software adapters are excluded.
- NVAPI provides best-effort fan RPM, core voltage, bus utilisation, thermal channels.
- psutil supplies process metadata and GPUWatch library information.
- Windows topology, CPU sets, processor power information, memory, pagefiles, physical
  interfaces, service manager and English PDH counters supply CPUWatch system data.
- NtQuerySystemInformation supplies process times and memory in one bulk snapshot.
  Creation FILETIME distinguishes processes that reuse a PID.

## Rebuild

Use a clean x64 Python 3.13 or 3.14 environment. Install the official NVIDIA binding even
on a build machine without an NVIDIA driver so the executable works on both host types.
Avoid installing the deprecated package named `pynvml`.

```bat
python -m pip install -r requirements.txt pyinstaller
python -B -m unittest discover -v
build.cmd --verify-only
```

The verification build writes `dist\gpuwatch.exe` and leaves the root executable alone.
Normal `build.cmd` also copies the built executable to `gpuwatch.exe` in the repository root.
Both builds keep the windowed, one-file, UAC-admin packaging and embedded icon.
Run `python gpuwatch.py` to use the same entry point from source.

## Tests

Run `python -B -m unittest discover -v` from this folder. The tests use synthetic counters,
mocked actions, headless Rich views and read-only Windows checks. They need no GPU or
administrator access. The original GPU regression fixtures import the Python NVIDIA
binding directly even when the driver is absent.

## License

Licensed under the [MIT License](LICENSE).
