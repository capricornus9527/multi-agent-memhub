param([Parameter(Mandatory)][string] $Folder)

# Assembly.LoadFile in probe_desktop.ps1 inherits the probe process's DPI context.
# Also verify both embedded manifests and ask Windows about the actual EXE's HWND.
$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$candidate = Get-Item -LiteralPath $Folder
if (!$candidate.PSIsContainer -or $candidate.Parent.FullName -ne $root -or
    $candidate.Name -notmatch '^\.test-wave-b-.+$' -or $candidate.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint)) {
    throw 'Expected a direct .test-wave-b-* directory under the project root.'
}
$build = Get-Content -LiteralPath (Join-Path $candidate.FullName 'BUILD.json') -Raw | ConvertFrom-Json
$portable = Join-Path $candidate.FullName 'MemoBridge-portable.zip'
$setup = Join-Path $candidate.FullName 'MemoBridge-Setup.exe'
$manifest = [IO.File]::ReadAllText((Join-Path $root 'desktop/app.manifest'))
$temp = Join-Path $root ('.test-dpi-' + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $temp
try {
    # No runtime or server in this copy. The form remains available with its local startup message.
    if ((Get-FileHash -LiteralPath $portable).Hash -ne $build.outputs.'MemoBridge-portable.zip') {
        throw 'Portable archive hash mismatch.'
    }
    $zip = [IO.Compression.ZipFile]::OpenRead($portable)
    try {
        foreach ($name in 'MemoBridge.exe','Microsoft.Web.WebView2.Core.dll','Microsoft.Web.WebView2.WinForms.dll','WebView2Loader.dll') {
            [IO.Compression.ZipFileExtensions]::ExtractToFile($zip.GetEntry($name), (Join-Path $temp $name))
        }
    } finally { $zip.Dispose() }
    $exe = Join-Path $temp 'MemoBridge.exe'
    foreach ($file in $exe, $setup) {
        $name = Split-Path -Leaf $file
        if ((Get-FileHash -LiteralPath $file).Hash -ne $build.outputs.$name -or
            ![Text.Encoding]::UTF8.GetString([IO.File]::ReadAllBytes($file)).Contains($manifest)) {
            throw "Build or embedded manifest mismatch: $name"
        }
    }

    Add-Type -TypeDefinition @'
using System;
using System.Runtime.InteropServices;
using System.Text;

public static class MemoBridgeDpiProbe
{
    delegate bool Callback(IntPtr hwnd, IntPtr param);
    [DllImport("user32")] static extern bool EnumWindows(Callback callback, IntPtr param);
    [DllImport("user32")] static extern int GetWindowThreadProcessId(IntPtr hwnd, out int pid);
    [DllImport("user32", CharSet=CharSet.Unicode)] static extern int GetWindowText(IntPtr hwnd, StringBuilder buf, int n);
    [DllImport("user32")] public static extern bool PostMessage(IntPtr hwnd, int msg, IntPtr w, IntPtr l);
    [DllImport("user32")] public static extern uint GetDpiForWindow(IntPtr hwnd);
    [DllImport("user32")] public static extern IntPtr GetWindowDpiAwarenessContext(IntPtr hwnd);
    [DllImport("user32")] public static extern bool AreDpiAwarenessContextsEqual(IntPtr a, IntPtr b);

    public static IntPtr Find(int processId)
    {
        IntPtr result = IntPtr.Zero;
        EnumWindows(delegate(IntPtr hwnd, IntPtr param) {
            int pid;
            GetWindowThreadProcessId(hwnd, out pid);
            if (pid != processId) return true;
            var buf = new StringBuilder(256);
            GetWindowText(hwnd, buf, 256);
            if (buf.ToString() != "忆桥 MemoBridge") return true;
            result = hwnd;
            return false;
        }, IntPtr.Zero);
        return result;
    }
}
'@
    $start = [Diagnostics.ProcessStartInfo]::new($exe)
    $start.WorkingDirectory = $temp
    $start.UseShellExecute = $false
    $start.WindowStyle = 'Hidden'
    $start.Arguments = '--no-pet --root "' + (Join-Path $temp 'data') + '"'
    foreach ($key in 'LOCALAPPDATA','APPDATA','CODEX_HOME','GEMINI_HOME','XDG_CONFIG_HOME','USERPROFILE','HOME','TEMP','TMP','TMPDIR') {
        $start.Environment[$key] = [IO.Directory]::CreateDirectory((Join-Path $temp $key)).FullName
    }
    $handle = [IntPtr]::Zero
    $child = [Diagnostics.Process]::Start($start)
    try {
        for ($i = 0; $i -lt 200 -and !$child.HasExited; $i++) {
            $handle = [MemoBridgeDpiProbe]::Find($child.Id)
            if ($handle -ne [IntPtr]::Zero) { break }
            Start-Sleep -Milliseconds 50
        }
        if ($handle -eq [IntPtr]::Zero) { throw 'No MemoBridge window.' }
        $context = [MemoBridgeDpiProbe]::GetWindowDpiAwarenessContext($handle)
        $dpi = [MemoBridgeDpiProbe]::GetDpiForWindow($handle)
        if (!$dpi -or ![MemoBridgeDpiProbe]::AreDpiAwarenessContextsEqual($context, -4)) {
            throw "Expected PerMonitorV2; measured $dpi DPI."
        }
        Write-Output "MemoBridge.exe PerMonitorV2 DPI=$dpi, both embedded manifests verified."
    } finally {
        if ($handle -ne [IntPtr]::Zero) { [void][MemoBridgeDpiProbe]::PostMessage($handle, 0x10, 0, 0) }
        if (!$child.WaitForExit(5000)) { $child.Kill($true); $child.WaitForExit() }
        $child.Dispose()
    }
} finally {
    $dir = Get-Item -LiteralPath $temp
    if ($dir.Parent.FullName -ne $root -or $dir.Name -notmatch '^\.test-dpi-[a-f0-9]{32}$' -or
        $dir.Attributes.HasFlag([IO.FileAttributes]::ReparsePoint) -or
        (Get-ChildItem -LiteralPath $temp -Recurse -Force -Attributes ReparsePoint)) {
        throw "Unexpected cleanup target: $temp"
    }
    Remove-Item -LiteralPath $dir.FullName -Recurse -Force
}
