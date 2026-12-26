using System;
using System.Collections.Generic;
using System.ComponentModel;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Threading;
using System.Threading.Tasks;
using System.Web.Script.Serialization;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;
using Microsoft.Win32.SafeHandles;
using InstallLayout = global::Layout;

internal sealed class HubWindow : DpiForm
{
    private readonly WebView2 view = new WebView2 { Dock = DockStyle.Fill };
    private readonly Label message = new Label {
        Dock = DockStyle.Fill, TextAlign = ContentAlignment.MiddleCenter, Text = "正在打开 忆桥 MemoBridge…"
    };
    private readonly NotifyIcon tray = new NotifyIcon();
    private readonly Process server = new Process();
    private readonly string options, userRoot, installRoot, restartOptions;
    private SafeFileHandle job;
    private readonly TaskCompletionSource<bool> browserExited = new TaskCompletionSource<bool>();
    private readonly TaskCompletionSource<bool> serverExited = new TaskCompletionSource<bool>();
    private CoreWebView2Environment browser;
    private EventWaitHandle ready, abort;
    private readonly EventWaitHandle wake, instance;
    private readonly Label legacyNotice = new Label {
        Dock = DockStyle.Top, AutoSize = true, Visible = false, Padding = new Padding(8),
        BackColor = SystemColors.Info, ForeColor = SystemColors.InfoText, UseMnemonic = false
    };
    private RegisteredWaitHandle listener, legacyListener, abortListener;
    private bool serverStarted, closing, drained, exitRequested;
    private bool startHidden;
    private readonly TaskCompletionSource<bool> opening = new TaskCompletionSource<bool>();

    [STAThread]
    static int Main(string[] args)
    {
        Application.EnableVisualStyles();
        string health = null;
        try {
            string root = null, localAppData = null;
            int port = 0;
            bool pet = true, trayOnly = false;
            for (int i = 0; i < args.Length; ++i) {
                if (i == args.Length - 1 && Array.IndexOf(new[] { "--root", "--local-app-data", "--port", "--health" }, args[i]) >= 0)
                    throw new ArgumentException("启动选项缺少参数。");
                if (args[i] == "--root" && ++i < args.Length) root = args[i];
                else if (args[i] == "--local-app-data" && ++i < args.Length)
                    localAppData = InstallLayout.Plain(args[i].TrimEnd('\\'));
                else if (args[i] == "--tray") trayOnly = true;
                else if (args[i] == "--no-pet") pet = false;
                else if (args[i] == "--port" && ++i < args.Length) port = int.Parse(args[i]);
                else if (args[i] == "--health" && ++i < args.Length) {
                    health = args[i];
                    if (!Regex.IsMatch(health, @"\A[0-9a-f]{32}\z"))
                        throw new ArgumentException("更新检查标识无效");
                }
                else throw new ArgumentException("启动选项无效");
            }
            if (localAppData != null) {
                if (File.Exists(localAppData))
                    throw new ArgumentException("本机应用数据路径必须为目录。");
                Environment.SetEnvironmentVariable("LOCALAPPDATA", localAppData);
            }
            string standard = Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA"), "MemHub");
            root = InstallLayout.Plain((root ?? standard).TrimEnd('\\'));
            string executable = InstallLayout.Plain(Assembly.GetExecutingAssembly().Location);
            EventWaitHandle wake;
            using (var ready = health == null ? null : EventWaitHandle.OpenExisting(@"Local\MemoBridge-Ready-" + health))
            using (var abort = health == null ? null : EventWaitHandle.OpenExisting(@"Local\MemoBridge-Abort-" + health))
            using (var instance = AcquireInstance(root, executable, out wake, !trayOnly)) {
                if (instance == null) return health == null ? 0 : 1;
                string argsRoot = String.Equals(root, standard, StringComparison.OrdinalIgnoreCase)
                    ? "" : "--root " + InstallLayout.Args(new[] { root });
                if (localAppData != null)
                    argsRoot += (argsRoot.Length == 0 ? "" : " ") + "--local-app-data " + InstallLayout.Args(new[] { localAppData });
                using (wake)
                using (var window = new HubWindow(root, argsRoot, executable, port, pet, wake, instance)) {
                    window.ready = ready;
                    window.abort = abort;
                    window.startHidden = trayOnly && health == null;
                    // 托盘启动不会触发 Shown，先创建句柄再将启动回调交给消息循环。
                    window.CreateHandle();
                    window.BeginInvoke((Action)window.Startup);
                    Application.Run(window);
                    return window.ready == null ? 0 : 1;
                }
            }
        } catch (Exception ex) {
            if (health == null)
                MessageBox.Show(ex.Message, "忆桥 MemoBridge 启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    internal static EventWaitHandle AcquireInstance(string root, string executable, out EventWaitHandle wake,
                                                    bool wakeExisting = true)
    {
        string rootKey, programKey;
        using (var hash = SHA256.Create()) {
            // 保留旧版占用同一资料根时使用的命名事件。
            rootKey = @"Local\MemHub-" + BitConverter.ToString(hash.ComputeHash(Encoding.UTF8.GetBytes(root.ToUpperInvariant())));
            string fingerprint;
            using (var exe = File.OpenRead(executable)) fingerprint = BitConverter.ToString(hash.ComputeHash(exe));
            string identity = executable.ToUpperInvariant() + "\0" + fingerprint;
            string manifest = Path.Combine(Path.GetDirectoryName(executable), "MANIFEST.json");
            if (File.Exists(manifest)) {
                using (var package = File.OpenRead(manifest))
                    identity += "\0" + BitConverter.ToString(hash.ComputeHash(package));
            }
            programKey = rootKey + "-" + BitConverter.ToString(hash.ComputeHash(Encoding.UTF8.GetBytes(identity)));
        }

        wake = null;
        // 新版并发启动时，先把资料根占用和唤醒信号一起登记好。
        using (var startup = new Mutex(false, rootKey + "-startup")) {
            try {
                if (!startup.WaitOne(5000)) throw new InvalidOperationException("另一个 忆桥 MemoBridge 正在启动，请稍后重试。\n" + root);
            } catch (AbandonedMutexException) {
                // 上次启动中断，当前线程已取得启动锁。
            }
            try {
                bool first;
                var instance = new EventWaitHandle(false, EventResetMode.AutoReset, rootKey, out first);
                if (first) {
                    try {
                        wake = new EventWaitHandle(false, EventResetMode.AutoReset, programKey);
                        return instance;
                    } catch {
                        instance.Dispose();
                        throw;
                    }
                }
                using (instance) {
                    EventWaitHandle active;
                    if (EventWaitHandle.TryOpenExisting(programKey, out active)) {
                        using (active) { if (wakeExisting) active.Set(); }
                        return null;
                    }
                }
            } finally {
                startup.ReleaseMutex();
            }
        }
        throw new InvalidOperationException("已有忆桥 MemoBridge 或旧版程序（MemHub.exe）占用同一资料目录。请从原窗口的托盘菜单退出，等本机服务完成保存并退出后再打开此入口。\n"
            + "资料目录：" + root + "\n请求启动的程序：" + executable);
    }

    internal HubWindow(string root, string argsRoot, string executable, int port, bool pet,
                       EventWaitHandle wake, EventWaitHandle instance)
    {
        userRoot = root;
        installRoot = Directory.GetParent(Path.GetDirectoryName(executable)).Parent.FullName;
        restartOptions = argsRoot + (pet ? "" : " --no-pet");
        options = argsRoot + " web --desktop-host --port " + port + (pet ? "" : " --no-pet");
        this.wake = wake;
        this.instance = instance;
        Text = "忆桥 MemoBridge";
        // WinForms 的 ExecutablePath 会把目录名中的 %xx 当成 URI 转义。
        Icon = Icon.ExtractAssociatedIcon(executable);
        StartPosition = FormStartPosition.CenterScreen;
        Size = new Size(1220, 820);
        MinimumSize = new Size(760, 520);
        BackColor = Color.White;
        Font = SystemFonts.MessageBoxFont;
        Controls.Add(view);
        Controls.Add(message);
        legacyNotice.Text = "旧入口未启动。切换前请先退出当前程序并等待保存完成。（点击此处关闭提示）\n"
            + "当前程序：" + executable + "\n资料目录：" + root;
        legacyNotice.Click += delegate { legacyNotice.Hide(); };
        Controls.Add(legacyNotice);
        tray.Icon = Icon;
        tray.Text = "忆桥 MemoBridge";
        tray.DoubleClick += delegate { RestoreWindow(); };
        var menu = new ContextMenuStrip();
        menu.Items.Add("打开 忆桥 MemoBridge", null, delegate { RestoreWindow(); });
        menu.Items.Add("查看启动位置", null, delegate {
            MessageBox.Show(this, "程序：" + executable + "\n资料目录：" + root, Text);
        });
        menu.Items.Add("创建桌面快捷方式", null, delegate {
            try {
                MessageBox.Show(this, Shortcuts.Desktop(installRoot, argsRoot), Text);
            }
            catch (Exception ex) { MessageBox.Show(this, ex.Message, Text); }
        });
        menu.Items.Add("退出管理台", null, delegate { ExitWindow(); });
        tray.ContextMenuStrip = menu;
        tray.Visible = true;
    }

    void RestoreWindow()
    {
        if (closing) return;
        startHidden = false;
        Show();
        if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
        Activate();
        opening.TrySetResult(true);
    }

    protected override void SetVisibleCore(bool value)
    {
        base.SetVisibleCore(value && !startHidden);
    }

    private void StartServer()
    {
        if ((userRoot + "\\").StartsWith(installRoot + "\\", StringComparison.OrdinalIgnoreCase)
            || (installRoot + "\\").StartsWith(userRoot + "\\", StringComparison.OrdinalIgnoreCase))
            throw new IOException("用户资料目录必须与安装目录相互独立。");
        Directory.CreateDirectory(InstallLayout.Plain(userRoot));
        InstallLayout.Plain(userRoot);
        var home = InstallLayout.Home;
        // 先让随包解释器等待一个字节。绑定 Job 前即使窗口异常退出，管道 EOF 也不会启动业务。
        job = WebJob.Create();
        server.StartInfo = new ProcessStartInfo {
            FileName = Path.Combine(home, @"runtime\python.exe"),
            Arguments = "-B -u -X utf8 -c \"import sys; sys.stdin.buffer.read(1)==b'1' or sys.exit(1); "
                + "import runpy; sys.argv.pop(0); runpy.run_path(sys.argv[0], run_name='__main__')\" \""
                + Path.Combine(home, "hub.py") + "\" " + options,
            WorkingDirectory = userRoot, CreateNoWindow = true, UseShellExecute = false,
            RedirectStandardInput = true, RedirectStandardOutput = true, RedirectStandardError = true,
            StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
        };
        server.Start();
        serverStarted = true;
        server.Exited += delegate {
            try { BeginInvoke((Action)delegate {
                serverExited.TrySetResult(true);
                if (closing) return;
                if (ready != null) ExitWindow();
                else ShowFailure("本机服务已退出，请重新打开 忆桥 MemoBridge。");
            }); } catch (InvalidOperationException) { }
        };
        server.EnableRaisingEvents = true;
        if (!WebJob.AssignProcessToJobObject(job, server.Handle)) throw new Win32Exception();
        var input = server.StandardInput.BaseStream;
        input.WriteByte((byte)'1');
        input.Flush();
    }

    private void ShowFailure(string text)
    {
        view.Hide();
        message.Text = text;
        message.Show();
        message.BringToFront();
    }

    internal static ProcessStartInfo UpdateCommand(string installRoot, string restartOptions, string json)
    {
        var fields = new JavaScriptSerializer().Deserialize<Dictionary<string, string>>(json);
        string stage = fields["stage"], version = InstallLayout.Version(fields["version"]), digest = fields["digest"];
        string prefix = Path.Combine(installRoot, "staging") + "\\";
        if (fields.Count != 3 || !Regex.IsMatch(digest, @"\A[0-9a-f]{64}\z")
            || !stage.StartsWith(prefix, StringComparison.OrdinalIgnoreCase)
            || !Directory.Exists(InstallLayout.Plain(stage))
            || !Regex.IsMatch(stage.Substring(prefix.Length), @"\A[0-9a-f]{32}\\versions\\" + Regex.Escape(version) + @"\z"))
            throw new InvalidDataException("更新暂存位置或清单标识无效。");
        var updater = InstallLayout.Plain(Path.Combine(installRoot, "MemoBridgeUpdater.exe"));
        using (var self = Process.GetCurrentProcess())
            return new ProcessStartInfo {
                FileName = updater, WorkingDirectory = installRoot, UseShellExecute = false,
                Arguments = InstallLayout.Args(new[] {"--stage", stage, "--version", version, "--digest", digest,
                    "--wait", self.Id.ToString()}) + " " + restartOptions
            };
    }

    async Task CheckReady()
    {
        // 导航成功可能只是错误页。等本机概览确实加载后才允许更新器确认新版。
        var wait = Stopwatch.StartNew();
        while (!closing && ready != null && wait.Elapsed < TimeSpan.FromSeconds(15)) {
            string online = await view.ExecuteScriptAsync(
                "document.readyState === 'complete' && !!document.querySelector('#onlineDot.online') && !!state.overview.app_mode");
            if (closing || ready == null) return;
            if (online == "true" && !server.HasExited) {
                ready.Set();
                ready = null;
                return;
            }
            await Task.Delay(150);
        }
        if (!closing && ready != null) ExitWindow();
    }

    private async void Startup()
    {
        listener = ThreadPool.RegisterWaitForSingleObject(wake, delegate {
            try { BeginInvoke((Action)RestoreWindow); } catch (InvalidOperationException) { }
        }, null, Timeout.Infinite, false);
        legacyListener = ThreadPool.RegisterWaitForSingleObject(instance, delegate {
            try { BeginInvoke((Action)delegate {
                legacyNotice.Show();
                RestoreWindow();
            }); } catch (InvalidOperationException) { }
        }, null, Timeout.Infinite, false);
        try {
            if (abort != null)
                abortListener = ThreadPool.RegisterWaitForSingleObject(abort, delegate {
                    try { BeginInvoke((Action)ExitWindow); } catch (InvalidOperationException) { }
                }, null, Timeout.Infinite, true);
            StartServer();
            var errors = server.StandardError.ReadToEndAsync();
            var url = await server.StandardOutput.ReadLineAsync();
            var profile = await server.StandardOutput.ReadLineAsync();
            if (closing) return;
            if (url == null || profile == null) {
                string detail = await errors;
                throw new InvalidOperationException("本机服务未能启动。请检查安装及迁移状态。\n" + detail);
            }
            var start = new Uri(url);
            if (start.Scheme != "http" || start.Host != "127.0.0.1" || start.Port < 1)
                throw new InvalidDataException("无法确认本机管理台地址");
            if (startHidden) await opening.Task;
            if (closing) return;
            CoreWebView2Environment.GetAvailableBrowserVersionString();
            var env = await CoreWebView2Environment.CreateAsync(null, profile);
            if (closing) return;
            browser = env;
            browser.BrowserProcessExited += delegate { browserExited.TrySetResult(true); };
            await view.EnsureCoreWebView2Async(env);
            if (closing) return;
            var core = view.CoreWebView2;
            core.Settings.AreDevToolsEnabled = false;
            core.Settings.AreHostObjectsAllowed = false;
            core.Settings.IsStatusBarEnabled = false;
            core.Settings.AreDefaultContextMenusEnabled = false;
            string origin = start.GetLeftPart(UriPartial.Authority) + "/";
            core.NavigationStarting += (s, a) => { a.Cancel = !a.Uri.StartsWith(origin, StringComparison.Ordinal); };
            core.NewWindowRequested += (s, a) => { a.Handled = true; };
            core.DownloadStarting += (s, a) => { a.Cancel = true; };
            core.NavigationCompleted += async (s, a) => {
                if (closing) return;
                if (server.HasExited) return; // Exited 负责提示或结束健康检查
                if (!a.IsSuccess) {
                    ShowFailure("管理台未能载入，请关闭窗口后重试。");
                    if (ready != null) BeginInvoke((Action)ExitWindow);
                    return;
                }
                view.Show();
                message.Hide();
                view.Focus();
                if (ready == null) return;
                try { await CheckReady(); }
                catch (Exception) { if (!closing) ExitWindow(); }
            };
            core.Navigate(url);
            while (!closing) {
                string command = await server.StandardOutput.ReadLineAsync();
                if (command == null || closing) return;
                try {
                    // 由窗体启动，更新器不属于 Web 服务的 Job，并等待本进程完全退出。
                    using (Process.Start(UpdateCommand(installRoot, restartOptions, command))) { }
                    ExitWindow();
                }
                catch (Exception error) {
                    try {
                        var control = server.StandardInput.BaseStream;
                        control.WriteByte((byte)'F');
                        control.Flush();
                    } catch (IOException) { } catch (InvalidOperationException) { }
                    legacyNotice.Text = "更新未启动，当前版本可继续使用。请重新打开管理台后重试。\n" + error.Message;
                    legacyNotice.Show();
                    RestoreWindow();
                }
            }
        } catch (WebView2RuntimeNotFoundException) {
            ShowFailure("需要 Microsoft Edge WebView2 Runtime。请从微软官网安装后重新启动。");
        } catch (Exception ex) {
            if (!closing) ShowFailure("无法启动 忆桥 MemoBridge\n" + ex.Message);
        }
        if (!closing && ready != null) ExitWindow();
    }

    private void ExitWindow()
    {
        exitRequested = true;
        Close();
    }

    internal static bool ExitOnClose(string root)
    {
        try {
            string path = InstallLayout.Plain(Path.Combine(root, @"data\ui_prefs.json"));
            Dictionary<string, object> fields;
            using (var stream = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.Read | FileShare.Delete))
            using (var reader = new StreamReader(stream))
                fields = new JavaScriptSerializer().DeserializeObject(reader.ReadToEnd()) as Dictionary<string, object>;
            object action;
            return fields != null && fields.TryGetValue("close_action", out action)
                && string.Equals(action as string, "exit", StringComparison.Ordinal);
        }
        catch (IOException) { return false; }
        catch (UnauthorizedAccessException) { return false; }
        catch (ArgumentException) { return false; }
        catch (InvalidOperationException) { return false; }
    }

    protected override async void OnFormClosing(FormClosingEventArgs e)
    {
        base.OnFormClosing(e);
        if (e.Cancel || drained) return;
        bool userClosing = e.CloseReason == CloseReason.UserClosing;
        if (userClosing) {
            e.Cancel = true;
            Hide();
            if (!exitRequested && !ExitOnClose(userRoot)) return;
        }
        if (closing) return;
        closing = true;
        opening.TrySetResult(false);
        // 关闭标准输入发送 EOF。用户退出时保留消息循环等待服务完成在途保存。
        if (serverStarted) {
            try { server.StandardInput.Close(); }
            catch (IOException) { } // 服务已退出，管道已断开
        }
        if (!userClosing) return;
        legacyNotice.Hide();
        view.Dispose();
        message.Text = "正在等待本机服务保存并退出，请稍后重新打开 忆桥 MemoBridge。";
        message.Show();
        // 继续泵送 WinForms 消息。共享浏览器可能还被别的窗口持有，不能无限等待或直接终止。
        if (browser != null) await Task.WhenAny(browserExited.Task, Task.Delay(8000));
        if (serverStarted && !server.HasExited) await serverExited.Task;
        drained = true;
        if (!IsDisposed) BeginInvoke((Action)ExitWindow);
    }

    protected override void OnFormClosed(FormClosedEventArgs e)
    {
        closing = true;
        if (listener != null) listener.Unregister(null);
        if (legacyListener != null) legacyListener.Unregister(null);
        if (abortListener != null) abortListener.Unregister(null);
        tray.Visible = false;
        tray.Dispose();
        view.Dispose();
        server.Dispose();
        if (job != null) job.Dispose();
        base.OnFormClosed(e);
    }
}

internal static class WebJob
{
    [StructLayout(LayoutKind.Sequential)]
    struct ExtendedLimits {
        public long ProcessTime, JobTime;
        public uint Flags;
        public UIntPtr WorkingSetMin, WorkingSetMax;
        public uint ProcessLimit;
        public UIntPtr Affinity;
        public uint Priority, Scheduling;
        public ulong Reads, Writes, Others, ReadBytes, WrittenBytes, OtherBytes;
        public UIntPtr ProcessMemory, JobMemory, PeakProcess, PeakJob;
    }

    [DllImport("kernel32.dll", SetLastError=true)]
    static extern SafeFileHandle CreateJobObjectW(IntPtr attributes, IntPtr name);
    [DllImport("kernel32.dll", SetLastError=true)]
    static extern bool SetInformationJobObject(SafeFileHandle job, int type, ref ExtendedLimits limits, int size);
    [DllImport("kernel32.dll", SetLastError=true)]
    internal static extern bool AssignProcessToJobObject(SafeFileHandle job, IntPtr process);

    internal static SafeFileHandle Create()
    {
        const uint JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x2000;
        // 只管理直接启动的 Web 服务。由它启动的独立浮窗已有自己的生命周期。
        const uint JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK = 0x1000;
        var limits = new ExtendedLimits {
            Flags = JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK
        };
        var handle = CreateJobObjectW(IntPtr.Zero, IntPtr.Zero);
        if (handle.IsInvalid || !SetInformationJobObject(handle, 9, ref limits, Marshal.SizeOf(limits))) {
            var error = new Win32Exception();
            handle.Dispose();
            throw error;
        }
        return handle;
    }
}
