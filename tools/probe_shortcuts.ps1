$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$temp = Join-Path $root ('.test-shortcuts-' + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $temp
$previousTemp, $previousTmp = $env:TEMP, $env:TMP

try {
    $env:TEMP = $env:TMP = $temp
    $sdk = Join-Path $root '.build/webview2/sdk.nupkg'
    $build = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'build_desktop.py')
    $expected = [regex]::Match($build, 'SDK_SHA = "([a-f0-9]{64})"').Groups[1].Value
    if ((Get-FileHash -LiteralPath $sdk -Algorithm SHA256).Hash -ne $expected) { throw 'WebView2 SDK hash mismatch.' }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [IO.Compression.ZipFile]::OpenRead($sdk)
    try {
        foreach ($name in 'Microsoft.Web.WebView2.Core.dll', 'Microsoft.Web.WebView2.WinForms.dll') {
            [IO.Compression.ZipFileExtensions]::ExtractToFile(
                $archive.GetEntry("lib/net462/$name"), (Join-Path $temp $name))
        }
        [IO.Compression.ZipFileExtensions]::ExtractToFile(
            $archive.GetEntry('runtimes/win-x64/native/WebView2Loader.dll'), (Join-Path $temp 'WebView2Loader.dll'))
    } finally {
        $archive.Dispose()
    }

    $source = Join-Path $temp 'Probe.cs'
    Set-Content -LiteralPath $source -Encoding UTF8 -Value @'
using System;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;

internal static class Probe
{
    [STAThread]
    static int Main(string[] args)
    {
        if (args[0] == "-B") return PendingSave();
        if (args[0] == "--instance") return InstanceStatus(args[1], args[2]);
        Console.OutputEncoding = Encoding.UTF8;
        try {
            CheckShortcuts(args[0]);
            CheckInstances(args[0]);
            return 0;
        } catch (Exception error) {
            Console.Error.WriteLine(error.GetType().FullName + ": " + error.Message);
            return 1;
        }
    }

    static void CheckShortcuts(string temp)
    {
        string menu = Directory.CreateDirectory(Path.Combine(temp, "menu")).FullName;
        string oldFolder = Install(temp, "old", "MemHub.exe");
        string newFolder = Install(temp, "\u65b0\u7248 100% ready %20");
        string oldLink = Path.Combine(menu, "MemHub.lnk");
        string newLink = Path.Combine(menu, "MemoBridge.lnk");
        string arguments = "--root \"" + Path.Combine(temp, "data") + "\"";
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell", true));
        dynamic legacy = shell.CreateShortcut(oldLink);
        legacy.TargetPath = Path.Combine(oldFolder, "MemHub.exe");
        legacy.WorkingDirectory = oldFolder;
        legacy.IconLocation = legacy.TargetPath + ",0";
        legacy.Save();
        byte[] before = File.ReadAllBytes(oldLink);
        string report = Shortcuts.Create(newFolder, menu, arguments);
        Check(report.Contains(legacy.TargetPath) && report.Contains(newLink), "Missing old or new target.");
        Check(before.SequenceEqual(File.ReadAllBytes(oldLink)), "Old shortcut changed.");
        dynamic link = shell.CreateShortcut(newLink);
        Check(link.TargetPath == Path.Combine(newFolder, "MemoBridge.exe") && link.Arguments == arguments
              && link.WorkingDirectory == newFolder, "Alternate shortcut fields differ from the requested entry.");
        Shortcuts.Create(newFolder, menu, arguments);
        Check(Directory.GetFiles(menu, "*.lnk").Length == 2, "Matching shortcut was duplicated.");
        link.WorkingDirectory = oldFolder;
        link.Save();
        byte[] edited = File.ReadAllBytes(newLink);
        Shortcuts.Create(newFolder, menu, arguments);
        Check(edited.SequenceEqual(File.ReadAllBytes(newLink)), "Manually edited shortcut changed.");
        Check(File.Exists(Path.Combine(menu, "MemoBridge (2).lnk")), "No alternate for the edited shortcut.");
        Console.WriteLine("Shortcuts: old and manually edited entries preserved; alternate fields and repeated creation verified.");
    }

    static void CheckInstances(string temp)
    {
        string root = Path.Combine(temp, "data");
        string current = Path.Combine(Install(temp, "current instance"), "MemoBridge.exe");
        string another = Path.Combine(Install(temp, "another instance"), "MemoBridge.exe");
        string manifest = Path.Combine(Path.GetDirectoryName(current), "MANIFEST.json");
        File.WriteAllText(manifest, "fixture release 1");
        string legacyKey;
        using (var hash = SHA256.Create())
            legacyKey = @"Local\MemHub-" + BitConverter.ToString(hash.ComputeHash(Encoding.UTF8.GetBytes(root.ToUpperInvariant())));
        bool first;
        using (var legacy = new EventWaitHandle(false, EventResetMode.AutoReset, legacyKey, out first)) {
            Check(first, "Isolated legacy fixture already exists.");
            Check(FromAnotherProcess(root, current) == 3 && !legacy.WaitOne(0), "Launch woke a legacy instance.");
        }
        EventWaitHandle wake;
        using (var instance = HubWindow.AcquireInstance(root, current, out wake))
        using (wake) {
            Check(instance != null, "New installation did not acquire the root after legacy exit.");
            Check(FromAnotherProcess(root, current) == 0 && wake.WaitOne(0), "Repeat launch did not wake the matching window.");
            Check(FromAnotherProcess(root, another) == 3 && !wake.WaitOne(0), "Another installation woke the active window.");
            Check(FromAnotherProcess(root + "-separate", another) == 2, "Separate data roots cannot start independently.");
            File.AppendAllText(current, "different binary");
            Check(FromAnotherProcess(root, current) == 3 && !wake.WaitOne(0), "A different binary at the same path woke the active window.");
            File.Copy(typeof(Probe).Assembly.Location, current, true);
            File.WriteAllText(manifest, "fixture release 2");
            Check(FromAnotherProcess(root, current) == 3 && !wake.WaitOne(0), "A different package at the same path woke the active window.");
        }
        Check(FromAnotherProcess(root, another) == 2, "Another installation could not start after the active one exited.");
        Console.WriteLine("Instances: legacy conflict, path, binary and package mismatch, repeat wake, exit and independent roots verified across processes.");
        CheckWindow(temp, root, legacyKey, another);
    }

    // The test executable stands in for the packaged service. It cannot finish
    // its save or publish a startup URL until the controller releases it.
    static int PendingSave()
    {
        string id = Environment.GetEnvironmentVariable("PROBE_SAVE");
        using (var ready = EventWaitHandle.OpenExisting(id + "-ready"))
        using (var release = EventWaitHandle.OpenExisting(id + "-release")) {
            ready.Set();
            if (!release.WaitOne(30000)) return 1;
            File.WriteAllText("saved", "ok");
            return 0;
        }
    }

    static async Task<bool> WaitForRestore(Form window, Action signal)
    {
        var visible = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
        EventHandler changed = delegate { if (window.Visible) visible.TrySetResult(true); };
        window.VisibleChanged += changed;
        try {
            signal();
            return await Task.WhenAny(visible.Task, Task.Delay(3000)) == visible.Task;
        } finally {
            window.VisibleChanged -= changed;
        }
    }

    static void CheckWindow(string temp, string root, string legacyKey, string another)
    {
        string exe = typeof(Probe).Assembly.Location;
        string runtime = Directory.CreateDirectory(Path.Combine(temp, "runtime")).FullName;
        File.Copy(exe, Path.Combine(runtime, "python.exe"));
        Environment.SetEnvironmentVariable("PROBE_SAVE", legacyKey);
        bool restored = false, waiting = false, timedOut = false;
        using (var ready = new EventWaitHandle(false, EventResetMode.ManualReset, legacyKey + "-ready"))
        using (var release = new EventWaitHandle(false, EventResetMode.ManualReset, legacyKey + "-release"))
        using (var timeout = new System.Windows.Forms.Timer { Interval = 35000 }) {
            Task<int> contender = null;
            EventWaitHandle wake;
            using (var instance = HubWindow.AcquireInstance(root, exe, out wake))
            using (wake)
            using (var window = new HubWindow(root, "--root \"" + root + "\"", exe, 0, false, wake, instance)
                    { Opacity = 0, ShowInTaskbar = false }) {
                window.Shown += async delegate {
                    await Task.Yield();
                    if (!ready.WaitOne(5000)) { release.Set(); window.Close(); return; }
                    window.Hide();
                    restored = await WaitForRestore(window, delegate {
                        using (var legacy = EventWaitHandle.OpenExisting(legacyKey)) legacy.Set();
                    }) && window.Controls.OfType<Label>().Any(label =>
                        label.Visible && label.Text.Contains(root) && label.Text.Contains(exe));
                    window.Close();
                    if (!window.IsDisposed) {
                        waiting = await WaitForRestore(window, delegate { wake.Set(); })
                            && window.Controls.OfType<Label>().Any(label =>
                                label.Visible && label.Text.Contains("\u4fdd\u5b58") && !label.Text.Contains(exe));
                    }
                    contender = Task.Run(() => {
                        try {
                            return FromAnotherProcess(root, another);
                        } finally {
                            release.Set();
                        }
                    });
                };
                timeout.Tick += delegate { timedOut = true; release.Set(); Application.ExitThread(); };
                timeout.Start();
                Application.Run(window);
            }
            Check(!timedOut, "Window did not exit after the service stopped.");
            Check(contender != null, "Window did not start the service fixture.");
            int result = contender.Result;
            Console.WriteLine("Window: legacy feedback={0}, exit feedback={1}, pending save contender={2}", restored, waiting, result);
            Check(result == 3, "Window released its data root before the service finished saving.");
            Check(File.Exists(Path.Combine(temp, "saved")), "Pending save did not finish before window exit.");
            Check(restored, "Legacy launch had no visible feedback.");
            Check(waiting, "Repeat launch had no visible feedback during shutdown.");
            Check(FromAnotherProcess(root, another) == 2, "Data root unavailable after service exit.");
        }
    }

    static int InstanceStatus(string root, string executable)
    {
        try {
            EventWaitHandle wake;
            using (var instance = HubWindow.AcquireInstance(root, executable, out wake))
            using (wake) return instance == null ? 0 : 2;
        } catch (InvalidOperationException error) {
            return error.Message.Contains(root) && error.Message.Contains(executable) ? 3 : 1;
        }
    }

    static int FromAnotherProcess(string root, string executable)
    {
        using (var child = Process.Start(new ProcessStartInfo {
            FileName = typeof(Probe).Assembly.Location,
            Arguments = "--instance \"" + root + "\" \"" + executable + "\"",
            UseShellExecute = false, CreateNoWindow = true
        })) {
            if (!child.WaitForExit(10000)) {
                child.Kill();
                throw new Exception("Instance probe subprocess timed out.");
            }
            return child.ExitCode;
        }
    }

    static void Check(bool condition, string failure)
    {
        if (!condition) throw new Exception(failure);
    }

    static string Install(string temp, string name, string program = "MemoBridge.exe")
    {
        string path = Directory.CreateDirectory(Path.Combine(temp, name)).FullName;
        File.Copy(typeof(Probe).Assembly.Location, Path.Combine(path, program));
        return path;
    }
}
'@
    $csc = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
    $exe = Join-Path $temp 'Probe.exe'
    $compilerArgs = @(
        '/nologo', '/platform:x64', '/codepage:65001', '/main:Probe', "/out:$exe",
        "/win32manifest:$root/desktop/app.manifest", (Join-Path $root 'desktop/DpiForm.cs'),
        '/r:System.Windows.Forms.dll', '/r:System.Drawing.dll', '/r:System.IO.Compression.dll',
        '/r:System.IO.Compression.FileSystem.dll', "/r:$temp/Microsoft.Web.WebView2.Core.dll",
        "/r:$temp/Microsoft.Web.WebView2.WinForms.dll", $source,
        (Join-Path $root 'desktop/Shortcuts.cs'), (Join-Path $root 'desktop/Window.cs'), (Join-Path $root 'desktop/Setup.cs')
    )
    & $csc @compilerArgs
    if ($LASTEXITCODE -ne 0) { throw "Shortcut probe compilation exited with $LASTEXITCODE." }
    & $exe $temp
    if ($LASTEXITCODE -ne 0) { throw "Shortcut probe exited with $LASTEXITCODE." }
} finally {
    $env:TEMP, $env:TMP = $previousTemp, $previousTmp
    $resolved = (Resolve-Path -LiteralPath $temp).Path
    if ((Split-Path -Parent $resolved) -ne $root -or
        (Split-Path -Leaf $resolved) -notmatch '^\.test-shortcuts-[a-f0-9]{32}$') {
        throw "Unexpected probe directory: $resolved"
    }
    Remove-Item -LiteralPath $resolved -Recurse -Force
}
