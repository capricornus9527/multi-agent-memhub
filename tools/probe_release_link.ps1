$ErrorActionPreference = 'Stop'
$root = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$sdk = Join-Path $root '.build/webview2/sdk.nupkg'
$build = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'build_desktop.py')
$expected = [regex]::Match($build, 'SDK_SHA = "([a-f0-9]{64})"').Groups[1].Value
if ((Get-FileHash -LiteralPath $sdk -Algorithm SHA256).Hash -ne $expected) {
    throw 'WebView2 SDK hash mismatch.'
}
$updates = Get-Content -Raw -LiteralPath (Join-Path $root 'memhub/updates.py')
$repository = [regex]::Match($updates, 'REPOSITORY = "([\w-]+/[\w.-]+)"').Groups[1].Value
if (!$repository) { throw 'No fixed release repository in updates.py.' }
$releaseUrl = "https://github.com/$repository/releases/tag/v1.0.1"
$temp = Join-Path $root ('.test-release-link-' + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $temp

try {
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $archive = [IO.Compression.ZipFile]::OpenRead($sdk)
    try {
        $entries = @(
            'lib/net462/Microsoft.Web.WebView2.Core.dll'
            'lib/net462/Microsoft.Web.WebView2.WinForms.dll'
            'runtimes/win-x64/native/WebView2Loader.dll'
        )
        foreach ($name in $entries) {
            [IO.Compression.ZipFileExtensions]::ExtractToFile(
                $archive.GetEntry($name), (Join-Path $temp (Split-Path -Leaf $name)))
        }
    } finally {
        $archive.Dispose()
    }

    $source = Join-Path $temp 'Probe.cs'
    Set-Content -LiteralPath $source -Encoding UTF8 -Value @'
using System;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Text;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

class Probe
{
    [STAThread]
    static int Main(string[] args)
    {
        string release = args[0];
        var listener = new TcpListener(IPAddress.Loopback, 0);
        listener.Start();
        string origin = "http://127.0.0.1:" + ((IPEndPoint)listener.LocalEndpoint).Port + "/";
        var serving = ServeFixture(listener, release);
        int result = 1;
        using (var window = new Form { Opacity = 0, ShowInTaskbar = false })
        using (var view = new WebView2 { Dock = DockStyle.Fill })
        using (var timeout = new Timer { Interval = 20000 }) {
            window.Controls.Add(view);
            timeout.Tick += (sender, e) => {
                Console.Error.WriteLine("WebView2 probe timed out.");
                window.Close();
            };
            window.Shown += async (sender, e) => {
                try {
                    var env = await CoreWebView2Environment.CreateAsync(null, args[1]);
                    Console.WriteLine("WebView2Runtime=" + env.BrowserVersionString);
                    await view.EnsureCoreWebView2Async(env);
                    var core = view.CoreWebView2;
                    core.Settings.AreDevToolsEnabled = false;
                    core.Settings.AreHostObjectsAllowed = false;
                    core.Settings.IsStatusBarEnabled = false;
                    core.Settings.AreDefaultContextMenusEnabled = false;
                    int navigations = 0;
                    int requests = 0;
                    bool matched = false;
                    core.NavigationStarting += (s, a) => {
                        a.Cancel = !a.Uri.StartsWith(origin, StringComparison.Ordinal);
                        navigations++;
                        Console.WriteLine("NavigationStarting uri={0} cancel={1}", a.Uri, a.Cancel);
                    };
                    core.NewWindowRequested += (s, a) => {
                        a.Handled = true;
                        requests++;
                        matched = a.Uri == release && a.Handled;
                        Console.WriteLine("NewWindowRequested uri={0} handled={1} userInitiated={2}",
                            a.Uri, a.Handled, a.IsUserInitiated);
                    };
                    core.DownloadStarting += (s, a) => { a.Cancel = true; };
                    var loaded = new TaskCompletionSource<bool>(TaskCreationOptions.RunContinuationsAsynchronously);
                    core.NavigationCompleted += (s, a) => loaded.TrySetResult(a.IsSuccess);
                    core.Navigate(origin);
                    if (!await loaded.Task)
                        throw new InvalidOperationException("Loopback fixture failed to load.");
                    await serving;
                    int before = navigations;
                    string clicked = await core.ExecuteScriptAsync(
                        "(() => { const link = document.querySelector('#releaseInfo a'); " +
                        "document.addEventListener('click', event => { window.clicked = event.target === link; }); " +
                        "link.click(); return window.clicked === true; })()");
                    await Task.Delay(800);
                    bool stayed = core.Source == origin && before == navigations;
                    Console.WriteLine("DomClick={0} newWindowRequests={1} navigationAfterClick={2} source={3}",
                        clicked, requests, navigations - before, core.Source);
                    result = clicked == "true" && requests == 1 && matched && stayed ? 0 : 1;
                } catch (Exception error) {
                    Console.Error.WriteLine(error);
                } finally {
                    window.Close();
                }
            };
            timeout.Start();
            Application.Run(window);
        }
        listener.Stop();
        return result;
    }

    static async Task ServeFixture(TcpListener listener, string release)
    {
        using (var client = await listener.AcceptTcpClientAsync())
        using (var stream = client.GetStream())
        using (var reader = new StreamReader(stream, Encoding.ASCII, false, 1024, true)) {
            while (!String.IsNullOrEmpty(await reader.ReadLineAsync())) { }
            // Reproduce renderUpdates' original release anchor with a synthetic tag.
            byte[] body = Encoding.UTF8.GetBytes(
                "<!doctype html><meta charset=utf-8><div id=releaseInfo><a href=\"" + release +
                "\" target=\"_blank\" rel=\"noopener noreferrer\">Release notes</a></div>");
            byte[] header = Encoding.ASCII.GetBytes("HTTP/1.1 200 OK\r\nContent-Type: text/html\r\n" +
                "Content-Length: " + body.Length + "\r\nConnection: close\r\n\r\n");
            await stream.WriteAsync(header, 0, header.Length);
            await stream.WriteAsync(body, 0, body.Length);
        }
    }
}
'@
    $csc = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
    $exe = Join-Path $temp 'Probe.exe'
    $compilerArgs = @(
        '/nologo', '/platform:x64', "/out:$exe", '/r:System.Windows.Forms.dll', '/r:System.Drawing.dll',
        "/r:$temp/Microsoft.Web.WebView2.Core.dll", "/r:$temp/Microsoft.Web.WebView2.WinForms.dll", $source
    )
    & $csc @compilerArgs
    if ($LASTEXITCODE -ne 0) { throw "Compiler exited with $LASTEXITCODE." }
    & $exe $releaseUrl (Join-Path $temp 'profile')
    if ($LASTEXITCODE -ne 0) { throw "Release link baseline probe exited with $LASTEXITCODE." }
} finally {
    $resolved = (Resolve-Path -LiteralPath $temp).Path
    if ((Split-Path -Parent $resolved) -ne $root -or
        (Split-Path -Leaf $resolved) -notmatch '^\.test-release-link-[a-f0-9]{32}$') {
        throw "Unexpected probe directory: $resolved"
    }
    for ($attempt = 0; $attempt -lt 5; $attempt++) {
        try {
            Remove-Item -LiteralPath $resolved -Recurse -Force
            break
        } catch [IO.IOException] {
            if ($attempt -eq 4) { throw }
            Start-Sleep -Milliseconds 300
        }
    }
}
