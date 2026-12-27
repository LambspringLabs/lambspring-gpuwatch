"""Presentation and process descriptions shared by GPUWatch and CPUWatch.

Only the explicit process details and clipboard actions may expose full commands.
"""

import ntpath
import re
import sys

from rich.text import Text


MiB = 1024 * 1024


def filetime_to_unix(value):
    """Subtract in integer space before converting to psutil's Unix seconds."""
    return (value - 116444736000000000) / 10_000_000


def matches_filetime(filetime, created):
    """Compare exact native ticks or an exact supported Unix representation.

    psutil's Windows C extension casts the integer delta to double before
    division. Python int/int rounds only the quotient. Never use an epsilon
    or a rounded Unix timestamp to compare two native identities.
    """
    if isinstance(created, int) and created > 116444736000000000:
        return filetime == created
    return (created == filetime_to_unix(filetime)
            or created == float(filetime - 116444736000000000) / 10_000_000)


def hb(n, prec=1):
    """human bytes"""
    if n is None:
        return "-"
    n = float(n)
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    i = 0
    while abs(n) >= 1024 and i < len(units) - 1:
        n /= 1024
        i += 1
    return f"{n:.{0 if i < 2 else prec}f} {units[i]}"


def hb_short(n):
    if n is None:
        return "-"
    n = float(n)
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.1f} GiB"
    if n >= MiB:
        return f"{n / MiB:.0f} MiB"
    return f"{n / 1024:.0f} KiB"


def mib(n):
    return "-" if n is None else f"{n / MiB:,.0f}"


def pct(v, nd=0):
    return "-" if v is None else f"{v:.{nd}f}%"


def temp_style(t):
    if t is None:
        return "dim"
    return "green" if t < 65 else ("yellow" if t < 80 else "bold red")


def pct_style(p):
    if p is None:
        return "dim"
    return "green" if p < 50 else ("yellow" if p < 85 else "bold red")


def dur(seconds):
    if seconds is None:
        return "-"
    s = int(seconds)
    d, s = divmod(s, 86400)
    h, s = divmod(s, 3600)
    m, s = divmod(s, 60)
    if d:
        return f"{d}d{h:02d}h"
    if h:
        return f"{h}h{m:02d}m"
    return f"{m}m{s:02d}s"


def kv_lines(items):
    t = Text()
    for i, (label, value, style) in enumerate(items):
        if i:
            t.append("\n")
        t.append(f"{label:<12} ", style="dim")
        t.append(str(value), style=style or "")
    return t


def _glyphs():
    try:
        "█░".encode(sys.stdout.encoding or "utf-8")
        return "█", "░"
    except Exception:
        return "#", "."


FULL, EMPTY = _glyphs()


def bar(frac_a, frac_b, width, style_a="green", style_b="yellow"):
    frac_a = max(0.0, min(1.0, frac_a or 0))
    frac_b = max(0.0, min(1.0 - frac_a, frac_b or 0))
    a = int(round(frac_a * width))
    b = min(width - a, int(round(frac_b * width)))
    t = Text()
    t.append(FULL * a, style=style_a)
    t.append(FULL * b, style=style_b)
    t.append(EMPTY * max(0, width - a - b), style="dim")
    return t


STACK_HINTS = [  # (substring of lowercased dll basename, label, priority)
    ("torch_cuda", "PyTorch-CUDA", 1), ("c10_cuda", "PyTorch-CUDA", 1), ("torch_cpu", "PyTorch", 2),
    ("torch_python", "PyTorch", 2), ("tensorflow", "TensorFlow", 1), ("onnxruntime_providers_cuda", "ORT-CUDA", 1),
    ("onnxruntime_providers_tensorrt", "ORT-TRT", 1), ("onnxruntime_providers_dml", "ORT-DML", 1),
    ("onnxruntime", "ONNX-RT", 3), ("nvinfer", "TensorRT", 1), ("ggml-cuda", "ggml-CUDA", 1),
    ("ggml-vulkan", "ggml-Vulkan", 1), ("llama.dll", "llama.cpp", 2), ("ggml", "ggml", 3), ("cudnn", "cuDNN", 2),
    ("cublas", "cuBLAS", 3), ("cufft", "cuFFT", 4), ("cusparse", "cuSPARSE", 4), ("nvrtc", "NVRTC", 4),
    ("nccl", "NCCL", 3), ("libbitsandbytes", "bitsandbytes", 2), ("flash_attn", "FlashAttn", 2),
    ("xformers", "xformers", 3), ("nvoptix", "OptiX", 2), ("directml", "DirectML", 2), ("cudart", "CUDA-RT", 4),
    ("nvcuda.dll", "CUDA", 5), ("nvcuvid", "NVDEC", 5), ("nvencodeapi", "NVENC", 5), ("vulkan-1", "Vulkan", 6),
    ("d3d12.dll", "D3D12", 7), ("d3d11.dll", "D3D11", 8), ("d3d9.dll", "D3D9", 9), ("opengl32", "OpenGL", 8),
    ("opencl.dll", "OpenCL", 7), ("dxcore", "DXCore", 10), ("libwebgpu", "WebGPU", 6), ("dawn", "WebGPU", 6),
    ("nvml.dll", "NVML", 11), ("nvapi64", "NVAPI", 11), ("cupy", "CuPy", 2), ("jaxlib", "JAX", 2),
    ("triton", "Triton", 3), ("mlx", "MLX", 3), ("whisper", "whisper", 3), ("ctranslate2", "CTranslate2", 2),
    ("libcef", "CEF", 9), ("libglesv2", "ANGLE", 9), ("vcruntime140_1", "", 99),
]

KNOWN = {
    "dwm.exe": "Desktop Window Manager (compositor)", "explorer.exe": "Windows Explorer shell",
    "csrss.exe": "Win32 subsystem (console / GDI)", "winlogon.exe": "Windows logon",
    "nvcontainer.exe": "NVIDIA Container (driver services / telemetry)", "nvidia overlay.exe": "NVIDIA App overlay",
    "nvidia app.exe": "NVIDIA App", "nvdisplay.container.exe": "NVIDIA Display Container",
    "msmpeng.exe": "Microsoft Defender engine", "searchhost.exe": "Windows Search UI",
    "startmenuexperiencehost.exe": "Start menu", "shellexperiencehost.exe": "Shell experience host",
    "textinputhost.exe": "Text input host", "widgets.exe": "Windows widgets", "lockapp.exe": "Lock screen",
    "windowsterminal.exe": "Windows Terminal (GPU text renderer)", "audiodg.exe": "Audio device graph",
    "steam.exe": "Steam client", "steamwebhelper.exe": "Steam web helper (CEF)", "discord.exe": "Discord",
    "spotify.exe": "Spotify", "claude.exe": "Claude desktop", "code.exe": "VS Code", "cursor.exe": "Cursor",
    "msedge.exe": "Microsoft Edge", "chrome.exe": "Google Chrome", "firefox.exe": "Firefox",
    "msedgewebview2.exe": "Edge WebView2 (embedded browser)", "system": "Windows kernel",
    "wallpaper32.exe": "Wallpaper Engine", "wallpaper64.exe": "Wallpaper Engine", "taskmgr.exe": "Task Manager",
    "obs64.exe": "OBS Studio", "parsecd.exe": "Parsec", "blender.exe": "Blender", "unrealeditor.exe": "Unreal Editor",
    "unity.exe": "Unity Editor", "vmmem": "Hyper-V / WSL2 VM memory (CUDA inside WSL shows up here)",
    "vmmemwsl": "WSL2 VM (CUDA inside WSL shows up here)", "docker desktop.exe": "Docker Desktop",
    "ollama app.exe": "Ollama tray app", "jan.exe": "Jan AI", "gpt4all.exe": "GPT4All", "msty.exe": "Msty",
    "anythingllm.exe": "AnythingLLM", "applicationframehost.exe": "UWP app frame host",
    "runtimebroker.exe": "Runtime broker", "ctfmon.exe": "Text services", "systemsettings.exe": "Settings",
    "phoneexperiencehost.exe": "Phone Link", "powertoys.exe": "PowerToys", "sihost.exe": "Shell infrastructure host",
    "fontdrvhost.exe": "Font driver host", "rtkauduservice64.exe": "Realtek audio service",
    "nvsphelper64.exe": "NVIDIA ShadowPlay helper", "nvbroadcast.container.exe": "NVIDIA Broadcast",
    "gamebar.exe": "Xbox Game Bar", "gamingservices.exe": "Gaming services", "comfyui.exe": "ComfyUI",
    "lmstudio.exe": "LM Studio", "koboldcpp.exe": "KoboldCpp", "tabby.exe": "Tabby", "node.exe": "Node.js",
    "electron.exe": "Electron app", "wsl.exe": "WSL", "wslhost.exe": "WSL host", "wslservice.exe": "WSL service",
    "python.exe": "Python", "pythonw.exe": "Python (windowless)",
}


def _arg(args, *keys):
    for i, a in enumerate(args):
        for k in keys:
            if a == k and i + 1 < len(args):
                return args[i + 1]
            if a.startswith(k + "="):
                return a[len(k) + 1:]
    return None


def _chromium_role(args):
    typ = _arg(args, "--type")
    if not typ:
        return None
    if typ == "gpu-process":
        return "Chromium GPU process (renders the UI, owns its VRAM)"
    if typ == "renderer":
        return "Chromium renderer (tab / webview)"
    if typ == "utility":
        sub = _arg(args, "--utility-sub-type") or ""
        return f"Chromium utility: {sub.split('.')[-1] or sub}"
    if typ == "crashpad-handler":
        return "crash handler"
    return f"Chromium {typ}"


def _llama_args(args):
    m = _arg(args, "--model", "-m", "-hf", "--hf-repo")
    ctx = _arg(args, "--ctx-size", "-c")
    ngl = _arg(args, "--n-gpu-layers", "-ngl", "--gpu-layers")
    par = _arg(args, "--parallel", "-np")
    port = _arg(args, "--port")
    bits = []
    if m:
        bits.append(ntpath.basename(m) if len(ntpath.basename(m)) < 48 else ntpath.basename(m)[:45] + "...")
    if ctx:
        bits.append(f"ctx={ctx}")
    if ngl:
        bits.append(f"ngl={ngl}")
    if par:
        bits.append(f"parallel={par}")
    if port:
        bits.append(f":{port}")
    return " ".join(bits)



def runtime_labels(name, modules=(), services=()):
    """Identify observed runtimes. MSVC binaries alone tell us no source language."""
    exe = ntpath.basename(name or "").lower().removesuffix(".exe")
    labels = {}
    if exe in ("wslhost", "wslservice", "vmmemwsl", "wslrelay"):
        labels["WSL2"] = 0
    elif exe in ("vmwp", "vmms", "vmcompute", "vmmem"):
        labels["Hyper-V"] = 0
    elif exe == "dotnet":
        labels[".NET"] = 0
    elif re.fullmatch(r"python(?:\d+(?:\.\d+)?)?w?", exe):
        labels["Python"] = 0
    elif exe in ("node", "nodejs"):
        labels["Node/V8"] = 0
    elif exe == "electron":
        labels["Electron"] = 0
    elif exe in ("java", "javaw"):
        labels["Java"] = 0
    elif exe in ("unrealeditor", "unrealeditor-cmd", "ue4editor", "ue4editor-cmd"):
        labels["Unreal"] = 0
    elif exe == "unity":
        labels["Unity"] = 0
    if services:
        labels["Service"] = 0
    runtimes = {"clr.dll": ".NET", "coreclr.dll": ".NET", "jvm.dll": "Java", "libcef.dll": "CEF",
                "unityplayer.dll": "Unity", "node.dll": "Node/V8", "electron.dll": "Electron"}
    for module in modules:
        dll = ntpath.basename(module).lower()
        if dll in runtimes:
            labels[runtimes[dll]] = 0
        elif re.fullmatch(r"python3\d*t?(?:_d)?\.dll", dll):
            labels["Python"] = 0
        elif dll.startswith(("unrealeditor-", "ue4editor-")) and dll.endswith(".dll"):
            labels["Unreal"] = 0
        for sub, label, rank in STACK_HINTS:
            if label and (dll.startswith(sub) if len(sub) <= 5 else sub in dll):
                labels[label] = min(rank, labels.get(label, 99))
    return tuple(sorted(labels, key=labels.get))


# Handle both structured argv (including a value containing spaces) and nested
# commands, headers, URL parameters and connection strings inside one argument.
_SECRET_NAME = (r"(?:[\w.-]{0,64}[-_.])?(?:(?:db|sql)?pass(?:word|wd|phrase)?|pwd|"
                r"(?:access|refresh|auth|bearer|session|id)?[-_]?token|(?:x[-_]?)?api[-_]?key|"
                r"(?:client[-_]?)?secrets?(?:[-_]?key)?|private[-_]?key|key|cred(?:ential)?s?|jwt|"
                r"authorization|auth|cookie|session[-_]?id|signature|sig|connection[-_]?string)")
_SECRET_OPTION = re.compile(r"(?i)(?:[-/]{0,2}" + _SECRET_NAME + r"|[-/]p[w]?)[:=]?")
_SECRET_VALUE = re.compile(
    r"""(?ix)(?<![\w.])(?P<key>[-/]{0,2}""" + _SECRET_NAME + r"""["']?(?:\s*[:=]\s*|\s+)(?:Bearer\s+|Basic\s+)?)
         (?:"[^"]*"|'[^']*'|[^\s;&,]+)""")
_INLINE_SECRET = re.compile(r"""(?i)\b(?:bearer\s+\S+|sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[\w-]{12,}|"""
                            r"""github_pat_[\w-]+|eyJ[\w-]+\.[\w-]+\.[\w-]+|AKIA[A-Z0-9]{16})""")
_URL_LOGIN = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]{0,20}://)[^/\s@]+@")
_CONTROL = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_REDACTED = "[redacted]"


def redact_summary(text):
    text = _CONTROL.sub(" ", text)
    text = _URL_LOGIN.sub(r"\1[redacted]@", text)
    text = _SECRET_VALUE.sub(r"\g<key>[redacted]", text)
    return _INLINE_SECRET.sub(_REDACTED, text)


def _summary_args(argv):
    hide = False
    for value in argv:
        if hide:
            yield _REDACTED
            hide = False
        elif _SECRET_OPTION.fullmatch(value):
            yield value
            hide = True
        else:
            match = _SECRET_VALUE.match(value)
            if match and value[match.end("key") - 1] in ":=":
                yield match["key"] + _REDACTED
            else:
                yield redact_summary(value)


def _workload(name, args):
    """Recognize common commands without echoing inline code or encoded payloads."""
    lower = [a.lower() for a in args]

    def option(*keys):
        for i, token in enumerate(lower):
            if token in keys and i + 1 < len(args):
                return args[i + 1]
            for key in keys:
                if token.startswith((key + ":", key + "=")):
                    return args[i][len(key) + 1:]
        return ""

    def first_arg(suffixes):
        return next((ntpath.basename(a) for a in args if a.lower().endswith(suffixes)), "")

    if name in ("powershell.exe", "pwsh.exe"):
        path = option("-file", "-f") or first_arg(".ps1")
        if path:
            return f"PowerShell -File {ntpath.basename(path)}"
        if any(a in lower for a in ("-encodedcommand", "-enc", "-e")):
            return "PowerShell (encoded command)"
        cmd = option("-command", "-c")
        if cmd:
            # Only the initial command name and an optional module are useful.
            match = re.match(r"(?i)\s*(?:&\s*)?([\w.-]+)(?:\s+([\w.-]+))?", cmd)
            if match:
                command, module = match.groups()
                if command.lower() in ("import-module", "ipmo", "using"):
                    if not module and cmd in args and args.index(cmd) + 1 < len(args):
                        module = args[args.index(cmd) + 1]
                    return "PowerShell module " + (module or "(inline)")
                return "PowerShell -Command " + command
            return "PowerShell -Command (inline)"
        return "PowerShell"
    if name == "cmd.exe":
        for i, token in enumerate(lower):
            if token in ("/c", "/k"):
                cmd = args[i + 1] if i + 1 < len(args) else ""
                # cmd.exe can put a whole command in one token.
                command = cmd.split('"')[1] if cmd.startswith('"') else cmd.partition(" ")[0]
                return f"cmd {token} {ntpath.basename(command)}"
        return "Windows Command Prompt"
    if name in ("dotnet.exe", "cargo.exe", "msbuild.exe", "rustc.exe"):
        project = (option("--project") or first_arg((".csproj", ".fsproj", ".vbproj", ".sln", ".slnx",
                                                      ".vcxproj", ".proj", ".rs", ".dll")))
        config = option("-c", "--configuration", "/p:configuration", "-p:configuration", "--profile")
        if "--release" in lower:
            config = "Release"
        verb = args[0] if args and lower[0] in ("build", "run", "publish", "test", "clean", "restore", "watch",
                                                "pack", "check", "install", "bench", "start") else ""
        if name == "rustc.exe":
            verb = option("--crate-name")
        return " ".join(filter(None, (name[:-4], verb, ntpath.basename(project), config)))
    if name in ("node.exe", "bun.exe", "deno.exe", "yarn.exe", "npm.exe", "pnpm.exe", "npx.exe"):
        host = name[:-4]
        if any(a in lower for a in ("-e", "--eval", "-p", "--print")):
            return f"{host} (inline)"
        script = first_arg((".js", ".cjs", ".mjs", ".ts", ".tsx", ".jsx"))
        if not script:
            script = next((ntpath.basename(a) for a in args if not a.startswith("-")), "")
        manager = script.lower().partition(".")[0].removesuffix("-cli")
        if manager in ("npm", "pnpm", "yarn", "npx") or host in ("npm", "pnpm", "yarn", "npx"):
            tool = manager if manager in ("npm", "pnpm", "yarn", "npx") else host
            start = 0 if tool == host else next((i + 1 for i, a in enumerate(args) if a.endswith(script)), 0)
            return " ".join((tool, *args[start:start + 2]))
        return f"{host} {script}".rstrip()
    if name == "sqlservr.exe":
        instance = option("-s") or next((a[2:] for a in args if a.lower().startswith("-s")), "")
        return "SQL Server" + (f" instance {instance}" if instance else "")
    if name == "svchost.exe":
        group, service = option("-k"), option("-s")
        return "Service Host" + (f" group={group}" if group else "") + (f" service={service}" if service else "")
    if name == "wsl.exe":
        distro = option("-d", "--distribution")
        return "WSL" + (f" distribution {distro}" if distro else "")
    if name in ("unrealeditor.exe", "unrealeditor-cmd.exe", "ue4editor.exe", "ue4editor-cmd.exe"):
        project = first_arg(".uproject")
        return f"Unreal Editor {project}".rstrip()
    if name == "unity.exe":
        project = ntpath.basename(option("-projectpath").rstrip("\\/"))
        return f"Unity Editor {project}".rstrip()
    return None


def describe(e, ai=None, detail=False):
    if ai is None and detail and "detail_description" in e:
        return e["detail_description"]
    name = (e.get("name") or "").lower()
    cl = e.get("cmdline") or []
    args = list(_summary_args(cl[1:]))
    joined = " ".join(args)
    cwd = e.get("cwd")
    denied = e.get("denied")
    tail = ""
    if detail:
        tail = f"   [exe {e.get('exe') or '?'}]" + (f" [cwd {cwd}]" if cwd else "") + (
            f" [parent {e.get('parent')} ({e.get('ppid')})]" if e.get("parent") else "")

    def fin(txt):
        services = e.get("services")
        if services:
            txt = txt.rstrip() + ("   " if txt else "") + "Services: " + ", ".join(services)
        return redact_summary(txt + tail)

    if e.get("pending"):
        return fin(KNOWN.get(name) or "")
    task = _workload(name, args)
    if task:
        return fin(task)

    if name == "ollama.exe" or name.startswith("ollama_llama") or name.startswith("ollama-runner"):
        if "serve" in args:
            return fin("Ollama server (API :11434), spawns runner processes per model")
        if "runner" in args or name.startswith("ollama_llama"):
            loaded = ", ".join(m.get("name", "?") for m in getattr(ai, "ollama", ())) or "(see Ollama panel)"
            return fin(f"Ollama runner -> {loaded}   {_llama_args(args)}")
        if denied:
            return fin("Ollama process (cmdline hidden: run as admin to see role)")
        return fin("Ollama " + joined[:80])
    if name in ("llama-server.exe", "llama-cli.exe", "llama-bench.exe", "llama-simple.exe", "koboldcpp.exe",
                "llamafile.exe") or name.startswith("llama-"):
        model = _arg(args, "--model", "-m") or ""
        parent = (e.get("parent") or "").lower()
        if "ollama" in model.lower() or ntpath.basename(model).startswith("sha256-") or parent == "ollama.exe":
            loaded = ", ".join(m.get("name", "?") for m in getattr(ai, "ollama", ())) or "(model name: see Ollama panel)"
            return fin(f"Ollama runner (llama-server) -> {loaded}   {_llama_args(args)}")
        return fin(f"llama.cpp {name.replace('.exe', '')}: {_llama_args(args)}")
    if name in ("lm studio.exe", "lmstudio.exe"):
        if "--run-as-service" in args:
            return fin("LM Studio service (headless mode)")
        role = _chromium_role(args)
        if role:
            return fin("LM Studio UI: " + role)
        return fin("LM Studio main process")
    if name in ("python.exe", "pythonw.exe", "python3.exe") or name.startswith("python3"):
        script, mod, rest = None, None, []
        i = 0
        while i < len(args):
            a = args[i]
            if a == "-m" and i + 1 < len(args):
                mod, rest = args[i + 1], args[i + 2:]
                break
            if a == "-c":
                script, rest = "-c <inline>", []
                break
            if a.startswith("-"):
                i += 1
                continue
            script, rest = a, args[i + 1:]
            break
        env = ""
        exe = (e.get("exe") or "").lower()
        mm = re.search(r"[\\/](\.?venv[^\\/]*|envs[\\/][^\\/]+|conda[^\\/]*)[\\/]", exe)
        if mm:
            env = f"[{mm.group(1)}] "
        if denied and not cl:
            return fin("python (cmdline hidden: run as admin)")
        what = f"-m {mod}" if mod else (ntpath.basename(script) if script else "(REPL / embedded)")
        r = " ".join(rest)
        if len(r) > 70 and not detail:
            r = r[:67] + "..."
        out = f"{env}python {what} {r}".strip()
        if cwd and not detail:
            out += f"   (cwd {ntpath.basename(cwd.rstrip(chr(92))) or cwd})"
        return fin(out)
    role = _chromium_role(args)
    base = KNOWN.get(name)
    if role and base:
        return fin(f"{base}: {role}")
    if role:
        return fin(f"{name}: {role}")
    if base:
        return fin(base + (f"  {joined[:60]}" if joined and detail else ""))
    if denied and not cl:
        return fin("(cmdline hidden: run as admin)")
    if joined:
        return fin(joined if detail else joined[:110])
    return fin(e.get("exe") or "")
