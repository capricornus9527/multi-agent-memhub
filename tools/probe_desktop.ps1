param([Parameter(Mandatory)][string] $Folder)

# Run from PowerShell 7 x64. Only the disposable copies run, under a simulated profile.
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$candidate = Get-Item -LiteralPath $Folder
if (!$candidate.PSIsContainer -or $candidate.Parent.FullName -ne $root -or
    $candidate.Name -notmatch '^\.test-wave-b-.+$' -or $candidate.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {
    throw 'Expected a direct .test-wave-b-* directory under the project root.'
}
$setup = Join-Path $candidate.FullName 'MemoBridge-Setup.exe'
$portable = Join-Path $candidate.FullName 'MemoBridge-portable.zip'
$baseline = Join-Path $root 'dist\MemHub-portable.zip'
$build = Get-Content -LiteralPath (Join-Path $candidate.FullName 'BUILD.json') -Raw | ConvertFrom-Json
foreach ($file in $setup, $portable, $baseline) {
    if ((Get-Item -LiteralPath $file).Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {
        throw "Unexpected reparse point: $file"
    }
    $name = Split-Path -Leaf $file
    if ($file -ne $baseline -and (Get-FileHash -LiteralPath $file).Hash -ne $build.outputs.$name) {
        throw "Build output differs: $file"
    }
}
$prior = (Get-FileHash -LiteralPath $baseline).Hash
if ($prior -ne '184B629E41A80702FA93FF8490C5A761FA97C62FC28DAAF47DE29A278FCCD597') {
    throw 'Unexpected old ZIP. Review the baseline before executing.'
}
$temp = Join-Path $root ('.test-desktop-' + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $temp
$oldTemp, $oldTmp = $env:TEMP, $env:TMP

function Invoke-DesktopProbe([string] $directory, [string] $action) {
    $start = [Diagnostics.ProcessStartInfo]::new()
    $start.FileName = Join-Path $directory 'Probe.exe'
    $start.WorkingDirectory = $directory
    $start.UseShellExecute = $false
    $start.ArgumentList.Add($action)
    $start.Environment.Clear()
    foreach ($key in 'SystemRoot','WINDIR','SystemDrive','COMSPEC','OS','PATHEXT','PROCESSOR_ARCHITECTURE','NUMBER_OF_PROCESSORS','ProgramFiles','ProgramFiles(x86)','ProgramW6432') {
        $start.Environment[$key] = [Environment]::GetEnvironmentVariable($key)
    }
    $start.Environment['PATH'] = "$env:SystemRoot\System32;$env:SystemRoot"
    $start.Environment['USERPROFILE'] = $userDir
    $start.Environment['HOME'] = $userDir
    $start.Environment['HOMEDRIVE'] = $userDir.Substring(0,2)
    $start.Environment['HOMEPATH'] = $userDir.Substring(2)
    foreach ($key in 'LOCALAPPDATA','APPDATA','CODEX_HOME','GEMINI_HOME','XDG_CONFIG_HOME','TEMP','TMP','TMPDIR') {
        $start.Environment[$key] = [IO.Directory]::CreateDirectory((Join-Path $userDir $key)).FullName
    }
    $child = [Diagnostics.Process]::Start($start)
    try {
        if (!$child.WaitForExit(90000)) {
            $child.Kill($true)
            $child.WaitForExit()
            throw "$action timed out."
        }
        if ($child.ExitCode -ne 0) { throw "$action failed with exit code $($child.ExitCode)." }
    } finally { $child.Dispose() }
}

function Assert-ExtractedPackage([string] $directory, [string] $archive) {
    $zip = [IO.Compression.ZipFile]::OpenRead($archive)
    try {
        if ([IO.Directory]::GetFiles($directory, '*', 'AllDirectories').Length -ne $zip.Entries.Count) {
            throw "Unexpected payload count in $directory"
        }
        foreach ($entry in $zip.Entries) {
            $source = $entry.Open()
            $copy = [IO.File]::OpenRead((Join-Path $directory $entry.FullName))
            try {
                if ([Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($source)) -ne
                    [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($copy))) {
                    throw "Extracted file differs: $($entry.FullName)"
                }
            } finally { $source.Dispose(); $copy.Dispose() }
        }
        Write-Output "$(Split-Path -Leaf $directory) $($zip.Entries.Count) files verified"
    } finally { $zip.Dispose() }
}

try {
    $env:TEMP = $env:TMP = $temp
    $userDir = Join-Path $temp '用户 50%20'
    $old = Join-Path $temp '旧 版'
    $installed = Join-Path $temp '安 装%20'
    $unpacked = Join-Path $temp '便 携%25'
    [IO.Compression.ZipFile]::ExtractToDirectory($baseline, $old)
    [IO.Compression.ZipFile]::ExtractToDirectory($portable, $unpacked)
    Copy-Item -LiteralPath $setup -Destination $temp
    $source = Join-Path $temp 'Probe.cs'
    Set-Content -LiteralPath $source -Encoding utf8BOM -Value @'
using System;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.WinForms;

static class Probe
{
    const BindingFlags Hidden = BindingFlags.Instance | BindingFlags.NonPublic;
    static readonly string Local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
    [DllImport("kernel32.dll")] static extern uint GetCurrentThreadId();
    [DllImport("imm32.dll")] static extern bool ImmDisableIME(uint threadId);
    [DllImport("user32.dll")] static extern int GetDpiForWindow(IntPtr hwnd);

    static void Check(bool ok, string detail)
    {
        if (!ok) throw new InvalidOperationException(detail);
    }

    [STAThread]
    static int Main(string[] args)
    {
        try {
            // Keep third-party input helpers from retaining logs under the simulated profile.
            Check(ImmDisableIME(GetCurrentThreadId()), "Could not disable IME on the probe UI thread.");
            Application.EnableVisualStyles();
            if (args[0] == "setup") Install();
            else RunWindow(args[0]);
            return 0;
        } catch (Exception ex) {
            Console.Error.WriteLine(ex);
            return 1;
        }
    }

    // Never invoke Setup.Main, the install button or Shortcuts.Desktop: special folders
    // resolved by Windows can point to the real user even with redirected environment.
    static void Install()
    {
        string here = Directory.GetCurrentDirectory();
        string old = Path.Combine(here, "旧 版"), target = Path.Combine(here, "安 装%20");
        var setup = Assembly.LoadFile(Path.Combine(here, "MemoBridge-Setup.exe"));
        using (var form = (Form)Activator.CreateInstance(setup.GetType("Setup"), true)) {
            form.Opacity = 0;
            form.ShowInTaskbar = false;
            form.Show();
            int dpi = GetDpiForWindow(form.Handle);
            Console.WriteLine("Setup DPI={0} client={1}", dpi, form.ClientSize);
            Check(Math.Abs(form.ClientSize.Width - 546 * dpi / 96.0) <= 2
               && Math.Abs(form.ClientSize.Height - 258 * dpi / 96.0) <= 2, "Setup client size changed.");
            foreach (Control control in form.Controls) {
                Check(form.ClientRectangle.Contains(control.Bounds), "Clipped setup control: " + control.Text);
                foreach (Control other in form.Controls)
                    Check(control == other || !control.Bounds.IntersectsWith(other.Bounds), "Overlapping setup controls.");
            }
            form.Close();
        }
        var extract = setup.GetType("Setup").GetMethod("Extract", BindingFlags.NonPublic | BindingFlags.Static);
        extract.Invoke(null, new object[] { target });
        try {
            extract.Invoke(null, new object[] { old });
            throw new Exception("Setup overwrote an existing directory.");
        } catch (TargetInvocationException ex) {
            if (!(ex.InnerException is IOException)) throw;
        }
        var create = setup.GetType("Shortcuts").GetMethod("Create");
        dynamic shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell", true));
        foreach (string name in new [] {"Desktop", "Programs"}) {
            string folder = Directory.CreateDirectory(Path.Combine(here, name)).FullName;
            string first = Path.Combine(folder, "MemHub.lnk");
            dynamic legacy = shell.CreateShortcut(first);
            legacy.TargetPath = Path.Combine(old, "MemHub.exe");
            legacy.WorkingDirectory = old;
            legacy.IconLocation = legacy.TargetPath + ",0";
            legacy.Save();
            var original = File.ReadAllBytes(first);
            for (int i = 0; i < 2; i++) create.Invoke(null, new object[] {target, folder, ""});
            Check(System.Linq.Enumerable.SequenceEqual(original, File.ReadAllBytes(first)), "Original link changed.");
            Check(Directory.GetFiles(folder).Length == 2, "Unexpected shortcut count.");
            foreach (string dir in new [] {old, target}) {
                dynamic link = shell.CreateShortcut(dir == old ? first : Path.Combine(folder, "MemoBridge.lnk"));
                string exe = Path.Combine(dir, dir == old ? "MemHub.exe" : "MemoBridge.exe");
                Check(link.TargetPath == exe && link.WorkingDirectory == dir && link.Arguments == ""
                    && link.IconLocation.Replace(", ", ",") == exe + ",0", "Shortcut readback failed.");
            }
        }
        Console.WriteLine("Setup.Extract OK, existing directory rejected, simulated desktop and menu links preserved + reread.");
    }

    static void RunWindow(string mode)
    {
        bool old = mode == "old", portable = mode == "portable";
        string root = Path.Combine(Local, portable ? "新 用户%25" : "MemHub");
        string options = portable ? "--root \"" + root + "\"" : "";
        string exe = Path.Combine(Directory.GetCurrentDirectory(), old ? "MemHub.exe" : "MemoBridge.exe");
        var type = Assembly.LoadFile(exe).GetType("HubWindow");
        EventWaitHandle instance = null, wake;
        if (old) {
            wake = new EventWaitHandle(false, EventResetMode.AutoReset);
        } else {
            var acquire = type.GetMethod("AcquireInstance", BindingFlags.NonPublic | BindingFlags.Static);
            var args = new object[] {root, exe, null};
            instance = (EventWaitHandle)acquire.Invoke(null, args);
            Check(instance != null, "Expected a fresh instance.");
            wake = (EventWaitHandle)args[2];
        }
        var ctor = old ? new object[] {options, 0, false, wake}
                       : new object[] {root, options, exe, 0, false, wake, instance};
        using (instance)
        using (wake)
        using (var window = (Form)Activator.CreateInstance(type, Hidden, null, ctor, null)) {
            Check(window.Text == (old ? "MemHub" : "忆桥 MemoBridge"), "Unexpected window title.");
            window.Opacity = 0;
            window.ShowInTaskbar = false;
            ((NotifyIcon)type.GetField("tray", Hidden).GetValue(window)).Visible = false;
            var view = (WebView2)type.GetField("view", Hidden).GetValue(window);
            var message = (Label)type.GetField("message", Hidden).GetValue(window);
            var service = (Process)type.GetField("server", Hidden).GetValue(window);
            Process witness = null;
            Exception failure = null;
            bool requested = false;
            window.Shown += async delegate {
                try {
                    var timer = Stopwatch.StartNew();
                    do {
                        await Task.Delay(120);
                        if (timer.ElapsedMilliseconds > 35000)
                            throw new Exception("DOM not ready: " + message.Text);
                        if (view.CoreWebView2 == null || message.Visible) continue;
                        if (await view.ExecuteScriptAsync(@"document.readyState === 'complete'
                            && location.hostname === '127.0.0.1' && document.querySelector('#onlineDot.online') !== null
                            && state.overview.memories === " + (mode == "installed" ? "1" : "0") + @"
                            && state.overview.versions === state.overview.memories
                            && state.overview.app_mode && !!state.overview.csrf_token") == "true") break;
                    } while (true);
                    witness = Process.GetProcessById(service.Id);
                    // Retain the handle across OnFormClosed, which disposes the original Process.
                    Check(witness.Handle != IntPtr.Zero, "Missing service handle.");
                    Check(witness.MainModule.FileName == Path.Combine(Directory.GetCurrentDirectory(), @"runtime\python.exe"),
                          "Unexpected service executable.");
                    string views = Path.Combine(root, "views").Replace(@"\", @"\\").Replace("'", @"\'");
                    Check(await view.ExecuteScriptAsync("state.overview.views_dir === '" + views + "'") == "true"
                        && File.Exists(Path.Combine(root, @"data\hub.sqlite3"))
                        && Directory.Exists(Path.Combine(root, @"cache\WebView2")), "Unexpected user root.");
                    string project = Directory.CreateDirectory(Path.Combine(Local, "trial-project")).FullName
                        .Replace(@"\", @"\\").Replace("'", @"\'");
                    if (!old) {
                        int dpi = GetDpiForWindow(window.Handle);
                        var area = Screen.FromControl(window).WorkingArea;
                        var dpr = await view.ExecuteScriptAsync("window.devicePixelRatio");
                        Console.WriteLine("{0} DPI={1} DPR={2} bounds={3} workArea={4} min={5}",
                            mode, dpi, dpr, window.Bounds, area, window.MinimumSize);
                        Check(Math.Abs(Double.Parse(dpr, System.Globalization.CultureInfo.InvariantCulture) * 96 - dpi) < 1
                            && GetDpiForWindow(view.Handle) == dpi, "WebView2 pixel ratio differs from window DPI.");
                        Check(area.Contains(window.Bounds)
                            && Math.Abs(window.Width - Math.Min(area.Width, 1220 * dpi / 96.0)) <= 1
                            && Math.Abs(window.Height - Math.Min(area.Height, 820 * dpi / 96.0)) <= 1
                            && Math.Abs(window.MinimumSize.Width - Math.Min(area.Width, 760 * dpi / 96.0)) <= 1
                            && Math.Abs(window.MinimumSize.Height - Math.Min(area.Height, 520 * dpi / 96.0)) <= 1,
                            "Unexpected window dimensions or position.");
                        Check(await view.ExecuteScriptAsync(@"document.title.startsWith('忆桥 MemoBridge')
                            && document.querySelector('.brand strong').textContent === '忆桥 MemoBridge'
                            && document.querySelector('.brand img').naturalWidth > 0") == "true",
                            "Brand or application icon not loaded.");
                    }
                    if (mode == "installed") {
                        Check(await view.ExecuteScriptAsync(@"state.overview.scopes.some(s => s.scope === 'Trial'
                            && s.workspace_path.toLowerCase() === '" + project + @"'.toLowerCase())
                            && state.globalItems.some(m => m.slot === 'prompt.brand' && m.visibility === 'private'
                                && m.body === 'fixture-rule')
                            && getEffectivePrompts().some(p => p.template === 'fixture-rule')
                            && state.uiPrefs.hidden_prompts.includes('init_interview')") == "true",
                            "Old binding, private prompt or hidden preference missing.");
                    }
                    var theme = await view.ExecuteScriptAsync("state.uiPrefs.theme");
                    Check(theme == (mode == "installed" ? "\"dark\"" : "\"auto\""), "Unexpected saved theme: " + theme);
                    if (old) {
                        await view.ExecuteScriptAsync("document.querySelector('[data-theme-choice=dark]').click()");
                        for (int i = 0; i < 50 && await view.ExecuteScriptAsync("state.uiPrefs.theme") != "\"dark\""; i++)
                            await Task.Delay(100);
                        Check(await view.ExecuteScriptAsync("state.uiPrefs.theme") == "\"dark\"", "Old preference not saved.");
                        await view.ExecuteScriptAsync(@"window.upgradeProbe = 'pending';
                            (async () => {
                                await saveUiPrefs({field:'hidden_prompts', value:['init_interview']});
                                await api('/api/projects', {display_name:'Trial',workspace_path:'" + project + @"'});
                                await api('/api/import/apply',{items:[{action:'record',scope:'global',kind:'fact',
                                    title:'Trial',slot:'prompt.brand',body:'fixture-rule',visibility:'private',actor:'human'}]});
                                window.upgradeProbe='saved';
                            })().catch(e => { window.upgradeProbe = 'failed: '+e.message; });");
                        string result = "";
                        for (int i = 0; i < 100; i++) {
                            result = await view.ExecuteScriptAsync("window.upgradeProbe");
                            if (result != "\"pending\"") break;
                            await Task.Delay(100);
                        }
                        Check(result == "\"saved\"", "Old sample creation failed: " + result);
                    } else {
                        var bounds = window.Bounds;
                        window.WindowState = FormWindowState.Minimized;
                        Check(!window.Visible, "Minimized window was not hidden.");
                        using (var next = Process.Start(new ProcessStartInfo(exe, options + " --no-pet") {
                            UseShellExecute = false, CreateNoWindow = true
                        })) {
                            for (int i = 0; i < 100 && (!next.HasExited || !window.Visible); i++) await Task.Delay(100);
                            if (!next.HasExited) { next.Kill(); throw new Exception("Second process did not exit."); }
                            Check(next.ExitCode == 0 && window.Visible && !witness.HasExited, "Second launch failed to wake.");
                            Check(window.WindowState == FormWindowState.Normal && window.Bounds == bounds,
                                  "Window dimensions changed after wake.");
                        }
                    }
                    Console.WriteLine("{0} WebView2={1} DOM=online root=verified theme={2} wake={3}",
                        mode, view.CoreWebView2.Environment.BrowserVersionString, theme, old ? "skipped" : "OK");
                    requested = true;
                } catch (Exception ex) { failure = ex; }
                window.Close();
            };
            Application.Run(window);
            using (witness) {
                if (failure != null) throw failure;
                Check(requested && witness.WaitForExit(35000), "Service did not stop.");
                Console.WriteLine("{0} window closed, service exited {1}", mode, witness.ExitCode);
                Check(witness.ExitCode == 0, "Service exit failed.");
            }
        }
    }
}
'@
    $csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
    $exe = Join-Path $temp 'Probe.exe'
    & $csc /nologo /platform:x64 "/out:$exe" /r:System.Windows.Forms.dll /r:System.Drawing.dll /r:Microsoft.CSharp.dll "/r:$unpacked\Microsoft.Web.WebView2.Core.dll" "/r:$unpacked\Microsoft.Web.WebView2.WinForms.dll" "/win32manifest:$root/desktop/app.manifest" $source
    if ($LASTEXITCODE -ne 0) { throw "Compiler exited with $LASTEXITCODE." }
    Invoke-DesktopProbe $temp setup
    foreach ($mode in 'old','installed','portable') {
        $directory = @{old=$old; installed=$installed; portable=$unpacked}[$mode]
        Copy-Item -LiteralPath $exe -Destination $directory
        Invoke-DesktopProbe $directory $mode
        Remove-Item -LiteralPath (Join-Path $directory 'Probe.exe')
        Assert-ExtractedPackage $directory $(if ($mode -eq 'old') { $baseline } else { $portable })
    }
    if ((Get-FileHash -LiteralPath $baseline).Hash -ne $prior) { throw 'Old ZIP changed.' }
    Write-Output "Old ZIP unchanged $prior"
} finally {
    $env:TEMP, $env:TMP = $oldTemp, $oldTmp
    $resolved = Get-Item -LiteralPath $temp
    if ($resolved.Parent.FullName -ne $root -or $resolved.Name -notmatch '^\.test-desktop-[a-f0-9]{32}$' -or
        $resolved.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) { throw "Unexpected cleanup target: $temp" }
    # 已退出的窗口可能留下输入法辅助进程。只等待本轮模拟目录中确实占用日志的进程。
    $logs = Join-Path $resolved.FullName '用户 50%20\APPDATA\LocalLow\SogouPY\LOG\APP'
    if (Test-Path -LiteralPath $logs) {
        foreach ($file in Get-ChildItem -LiteralPath $logs -File -Filter 'SGTool_*.log') {
            if ($file.Name -notmatch '^SGTool_(\d+)\.log$') { continue }
            $owner = Get-Process -Id ([int]$Matches[1]) -ErrorAction SilentlyContinue
            if (!$owner -or $owner.ProcessName -ne 'SGTool' -or $owner.StartTime -lt $resolved.CreationTime) { continue }
            try {
                $stream = $file.Open([IO.FileMode]::Open, [IO.FileAccess]::Read, [IO.FileShare]::None)
                $stream.Dispose()
            } catch [IO.IOException] {
                Write-Output 'Waiting for the test profile log to be released.'
                if (!$owner.WaitForExit(420000)) { throw "Test profile log still in use: $temp" }
            } finally { $owner.Dispose() }
        }
    }
    if (Get-ChildItem -LiteralPath $resolved.FullName -Recurse -Force -Attributes ReparsePoint) {
        throw "Unexpected link in test profile: $temp"
    }
    for ($attempt = 0; $attempt -lt 40; $attempt++) {
        try { Remove-Item -LiteralPath $resolved.FullName -Recurse -Force; break }
        catch {
            if ($attempt -eq 39) { throw }
            Start-Sleep -Milliseconds 300
        }
    }
}
