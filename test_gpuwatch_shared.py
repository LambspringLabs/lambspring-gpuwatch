"""Cross-tab text behavior and automatic summary privacy."""

from types import SimpleNamespace
import unittest

import gpuwatch_shared as s


def command(name, *args, **extra):
    return dict(name=name, cmdline=(name, *args), **extra)


class SharedPresentationTests(unittest.TestCase):
    def test_missing_values_units_thresholds_and_width(self):
        for formatter in (s.hb, s.hb_short, s.pct, s.dur, s.mib):
            self.assertEqual(formatter(None), "-")
        self.assertEqual(s.hb(s.MiB), "1.0 MiB")
        self.assertEqual(s.hb_short(1024 * s.MiB), "1.0 GiB")
        self.assertEqual(s.dur(3700), "1h01m")
        self.assertEqual(s.pct(120.25, 2), "120.25%")
        self.assertEqual([s.pct_style(p) for p in (None, 49, 50, 85)], ["dim", "green", "yellow", "bold red"])
        self.assertEqual(s.temp_style(80), "bold red")
        self.assertEqual(len(s.bar(.5, .5, 7).plain), 7)
        self.assertIn("count", s.kv_lines([("count", 2, "green")]).plain)

    def test_runtime_evidence(self):
        self.assertEqual(s.runtime_labels("vmmemWSL"), ("WSL2",))
        self.assertEqual(s.runtime_labels("vmwp.exe"), ("Hyper-V",))
        self.assertEqual(s.runtime_labels("UnrealEditor.exe"), ("Unreal",))
        self.assertEqual(s.runtime_labels("node.exe"), ("Node/V8",))
        self.assertEqual(s.runtime_labels("electron.exe"), ("Electron",))
        self.assertEqual(s.runtime_labels("pythonw.exe"), ("Python",))
        self.assertEqual(s.runtime_labels("tool.exe", ["vcruntime140_1.dll", "msvcp140.dll"]), ())
        modules = ("CORECLR.dll", "clr.dll", "python313.dll", "UnityPlayer.dll", "jvm.dll",
                   "libcef.dll", "nvcuda.dll", "DirectML.dll", "vulkan-1.dll", "d3d12.dll", "torch_cuda.dll")
        labels = s.runtime_labels("tool.exe", modules, ("demo",))
        self.assertEqual(set(labels), {".NET", "Python", "Unity", "Java", "CEF", "CUDA", "DirectML",
                                      "Vulkan", "D3D12", "PyTorch-CUDA", "Service"})
        self.assertEqual(labels.count(".NET"), 1)
        self.assertNotIn("Rust", labels)

    def test_gpu_description_compatibility(self):
        ai = SimpleNamespace(ollama=[{"name": "demo-model"}])
        for args, fragment in (
                (("ollama.exe", "serve"), "Ollama server"),
                (("ollama.exe", "runner", "--ctx-size", "2048"), "demo-model   ctx=2048"),
                (("llama-server.exe", "-m", r"C:\models\demo.gguf", "--port", "8080"), "demo.gguf :8080"),
                (("LM Studio.exe", "--run-as-service"), "headless"),
                (("pythonw.exe", "-m", "package.test"), "python -m package.test"),
                (("python.exe", r"C:\src\example.py", "--all"), "python example.py --all"),
                (("explorer.exe",), "Windows Explorer"),
                (("chrome.exe", "--type=renderer"), "Chromium renderer"),
                (("msedge.exe", "--type=gpu-process"), "Chromium GPU process"),
                (("MsEdgeWebView2.exe", "--type=utility", "--utility-sub-type=foo.Audio"), "utility: Audio")):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, s.describe(command(*args), ai))

    def test_specialized_descriptions(self):
        for args, fragment in (
                (("pwsh.exe", "-File", r"C:\jobs\hourly.ps1"), "PowerShell -File hourly.ps1"),
                (("powershell.exe", "-Command", "Get-Process -Id 10"), "PowerShell -Command Get-Process"),
                (("pwsh.exe", "-c", "Import-Module Pester"), "PowerShell module Pester"),
                (("cmd.exe", "/c", r"C:\jobs\build.cmd"), "cmd /c build.cmd"),
                (("cmd.exe", "/K", "dir"), "cmd /k dir"),
                (("dotnet.exe", r"C:\apps\Test.dll"), "dotnet Test.dll"),
                (("dotnet.exe", "run", "--project", r"C:\src\Foo.csproj", "-c", "Release"),
                 "dotnet run Foo.csproj Release"),
                (("msbuild.exe", "Suite.sln", "/p:Configuration=Debug"), "Suite.sln Debug"),
                (("node.exe", r"C:\app\index.mjs"), "node index.mjs"),
                (("node.exe", r"C:\npm\npm-cli.js", "run", "start"), "npm run start"),
                (("pnpm.exe", "run", "test"), "pnpm run test"),
                (("rustc.exe", "--crate-name", "example", "main.rs"), "rustc example main.rs"),
                (("cargo.exe", "build", "--release"), "cargo build Release"),
                (("sqlservr.exe", "-sReports"), "SQL Server instance Reports"),
                (("wsl.exe", "--distribution", "Debian"), "WSL distribution Debian"),
                (("unrealeditor.exe", r"C:\world\Demo.uproject"), "Unreal Editor Demo.uproject"),
                (("Unity.exe", "-projectPath", r"C:\unity\Example"), "Unity Editor Example")):
            with self.subTest(fragment=fragment):
                self.assertIn(fragment, s.describe(command(*args)))
        desc = s.describe(command("svchost.exe", "-k", "Local", "-s", "Demo", services=("Demo", "Another")))
        self.assertIn("group=Local", desc)
        self.assertIn("Services: Demo, Another", desc)

    def test_automatic_summaries_hide_arguments_and_leave_source_untouched(self):
        for args in (("--api-key", "demo-value with spaces"), ("--token=demo-value",),
                     ("/password:demo-value",), ("--dbPassword=demo-value",),
                     ("-H", "Authorization: Bearer demo-value"), ("-H", "X-Api-Key: demo-value"),
                     ("https://user:demo-value@example.invalid/?token=demo-value",),
                     ("AUTH_TOKEN=demo-value",), ("--client-secret", "demo-value"),
                     ("-p", "demo-value"), ("--connection-string", "Server=local;Pwd=demo-value"),
                     ("--jwt", "demo-value"), ('{"password":"demo-value"}',)):
            with self.subTest(args=args):
                entry = command("test.exe", *args)
                for detail in (False, True):
                    description = s.describe(entry, detail=detail)
                    self.assertNotIn("demo-value", description)
                    self.assertIn("[redacted]", description)
                self.assertEqual(entry["cmdline"][1:], args)
        for args in (("python.exe", "-c", "print('demo-value')"),
                     ("pwsh.exe", "-EncodedCommand", "demo-value"),
                     ("node.exe", "--eval", "demo-value")):
            self.assertNotIn("demo-value", s.describe(command(*args), detail=True))
        self.assertNotIn("\n", s.redact_summary("one\ntwo"))
        self.assertNotIn("\x1b", s.redact_summary("\x1b[31m"))


if __name__ == "__main__":
    unittest.main()
