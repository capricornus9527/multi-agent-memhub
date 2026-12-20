using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Security.Cryptography;
using System.Text;
using System.Threading;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

internal sealed class HubWindow : DpiForm
{
    private readonly WebView2 view = new WebView2 { Dock = DockStyle.Fill };
    private readonly Label message = new Label {
        Dock = DockStyle.Fill, TextAlign = ContentAlignment.MiddleCenter, Text = "正在打开 忆桥 MemoBridge…"
    };
    private readonly NotifyIcon tray = new NotifyIcon();
    private readonly Process server = new Process();
    private readonly string options;
    private readonly EventWaitHandle wake, instance;
    private readonly Label legacyNotice = new Label {
        Dock = DockStyle.Top, AutoSize = true, Visible = false, Padding = new Padding(8),
        BackColor = SystemColors.Info, ForeColor = SystemColors.InfoText, UseMnemonic = false
    };
    private RegisteredWaitHandle listener, legacyListener;
    private bool serverStarted;
    private bool closing;

    [STAThread]
    static int Main(string[] args)
    {
        Application.EnableVisualStyles();
        try {
            string standard = Path.Combine(Environment.GetEnvironmentVariable("LOCALAPPDATA"), "MemHub");
            string root = standard;
            int port = 0;
            bool pet = true;
            for (int i = 0; i < args.Length; ++i) {
                if (args[i] == "--root" && ++i < args.Length) root = args[i];
                else if (args[i] == "--no-pet") pet = false;
                else if (args[i] == "--port" && ++i < args.Length) port = int.Parse(args[i]);
                else throw new ArgumentException("启动选项无效");
            }
            if (root.Length < 4 || root[1] != ':' || root[2] != '\\' || root.IndexOf('"') >= 0)
                throw new ArgumentException("用户资料目录必须为本机绝对路径");
            root = Path.GetFullPath(root).TrimEnd('\\');
            string executable = Assembly.GetExecutingAssembly().Location;
            EventWaitHandle wake;
            using (var instance = AcquireInstance(root, executable, out wake)) {
                if (instance == null) return 0;
                string argsRoot = String.Equals(root, standard, StringComparison.OrdinalIgnoreCase) ? "" : "--root \"" + root + "\"";
                using (wake)
                using (var window = new HubWindow(root, argsRoot, executable, port, pet, wake, instance)) Application.Run(window);
            }
            return 0;
        } catch (Exception ex) {
            MessageBox.Show(ex.Message, "忆桥 MemoBridge 启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }

    internal static EventWaitHandle AcquireInstance(string root, string executable, out EventWaitHandle wake)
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
                        using (active) active.Set();
                        return null;
                    }
                }
            } finally {
                startup.ReleaseMutex();
            }
        }
        throw new InvalidOperationException("已有忆桥 MemoBridge 或旧版 MemHub 实例占用同一资料目录。请从原窗口的托盘菜单退出，等本机服务完成保存并退出后再打开此入口。\n"
            + "资料目录：" + root + "\n请求启动的程序：" + executable);
    }

    internal HubWindow(string root, string argsRoot, string executable, int port, bool pet,
                       EventWaitHandle wake, EventWaitHandle instance)
    {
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
                MessageBox.Show(this, Shortcuts.Desktop(Path.GetDirectoryName(executable), argsRoot), Text);
            }
            catch (Exception ex) { MessageBox.Show(this, ex.Message, Text); }
        });
        menu.Items.Add("退出管理台", null, delegate { Close(); });
        tray.ContextMenuStrip = menu;
        tray.Visible = true;
        Resize += delegate { if (WindowState == FormWindowState.Minimized) Hide(); };
    }

    void RestoreWindow()
    {
        Show();
        if (WindowState == FormWindowState.Minimized) WindowState = FormWindowState.Normal;
        Activate();
    }

    protected override async void OnShown(EventArgs e)
    {
        base.OnShown(e);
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
            CoreWebView2Environment.GetAvailableBrowserVersionString();
            var home = AppDomain.CurrentDomain.BaseDirectory;
            server.StartInfo = new ProcessStartInfo {
                FileName = Path.Combine(home, @"runtime\python.exe"),
                Arguments = "-B -u -X utf8 hub.py " + options,
                WorkingDirectory = home, CreateNoWindow = true, UseShellExecute = false,
                RedirectStandardOutput = true, RedirectStandardError = true,
                StandardOutputEncoding = Encoding.UTF8, StandardErrorEncoding = Encoding.UTF8
            };
            server.Start();
            serverStarted = true;
            server.Exited += delegate {
                try { BeginInvoke((Action)delegate {
                    if (closing) Close();
                    else if (view.CoreWebView2 != null) {
                        message.Text = "本机服务已退出，请重新打开 忆桥 MemoBridge。";
                        message.Show();
                    }
                }); } catch (InvalidOperationException) { }
            };
            server.EnableRaisingEvents = true;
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
            var env = await CoreWebView2Environment.CreateAsync(null, profile);
            if (closing) return;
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
            core.NavigationCompleted += (s, a) => {
                if (closing) return;
                message.Visible = !a.IsSuccess;
                if (a.IsSuccess) view.Focus();
                else message.Text = "管理台未能载入，请关闭窗口后重试。";
            };
            core.Navigate(url);
        } catch (WebView2RuntimeNotFoundException) {
            message.Text = "需要 Microsoft Edge WebView2 Runtime。请从微软官网安装后重新启动。";
        } catch (Exception ex) {
            if (!closing) message.Text = "无法启动 忆桥 MemoBridge\n" + ex.Message;
        }
    }

    protected override void OnFormClosing(FormClosingEventArgs e)
    {
        base.OnFormClosing(e);
        if (e.Cancel || !serverStarted || server.HasExited) return;
        // 断开生命周期流。保留消息循环和两个事件，直到服务完成在途保存并自行退出。
        e.Cancel = true;
        Hide();
        if (closing) return;
        closing = true;
        legacyNotice.Hide();
        view.Dispose();
        message.Text = "正在等待本机服务保存并退出，请稍后重新打开 忆桥 MemoBridge。";
        message.Show();
    }

    protected override void OnFormClosed(FormClosedEventArgs e)
    {
        closing = true;
        if (listener != null) listener.Unregister(null);
        if (legacyListener != null) legacyListener.Unregister(null);
        tray.Visible = false;
        tray.Dispose();
        view.Dispose();
        server.Dispose();
        base.OnFormClosed(e);
    }
}
