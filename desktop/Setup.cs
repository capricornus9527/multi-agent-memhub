using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Windows.Forms;
using InstallLayout = global::Layout;

internal sealed class Setup : DpiForm
{
    [STAThread]
    static int Main(string[] args)
    {
        // 离线部署与验收共用安装路径；无界面模式不访问桌面、开始菜单或启动管理台。
        if (args.Length != 0) {
            args = InstallLayout.NormalizeOptions(args);
            if (args.Length < 2 || args[0] != "--extract" || args.Length % 2 != 0) return 2;
            for (int i = 2; i < args.Length; i += 2)
                if (args[i] != "--root" && args[i] != "--local-app-data") return 2;
            try { Extract(args[1], new ArraySegment<string>(args, 2, args.Length - 2)); return 0; }
            catch (Exception ex) { Console.Error.WriteLine(ex.Message); return 1; }
        }
        Application.EnableVisualStyles();
        Application.Run(new Setup());
        return 0;
    }

    private Setup()
    {
        Text = "安装忆桥 MemoBridge";
        Icon = Icon.ExtractAssociatedIcon(Assembly.GetExecutingAssembly().Location);
        StartPosition = FormStartPosition.CenterScreen;
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        ClientSize = new Size(546, 306);
        Font = SystemFonts.MessageBoxFont;
        var title = new Label { Left=24, Top=20, AutoSize=true, Text="忆桥 MemoBridge  ·  私人记忆中枢",
            Font = new Font(Font.FontFamily, 15, FontStyle.Bold) };
        var description = new Label { Left=25, Top=65, AutoSize=true };
        var path = new TextBox { Left=25, Top=98, Width=408, ReadOnly=true,
            Text=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), @"Programs\MemoBridge") };
        var browse = new Button { Left=444, Top=96, Width=76, Height=27, Text="更改…" };
        var shortcut = new CheckBox { Left=25, Top=140, Checked=true, AutoSize=true, Text="同时创建桌面快捷方式" };
        var launch = new CheckBox { Left=25, Top=169, Checked=true, AutoSize=true, Text="安装完成后立即启动忆桥" };
        var status = new Label { Left=25, Top=210, Width=360, Height=82 };
        var install = new Button { Left=405, Top=233, Text="安装", Width=115, Height=36 };
        bool working = false;
        Controls.AddRange(new Control[] { title, description, path, browse, shortcut, launch, status, install });
        Action showPlan = delegate {
            bool upgrade = File.Exists(Path.Combine(path.Text, "active.json")) || File.Exists(Path.Combine(path.Text, "MemoBridge.exe"));
            install.Text = upgrade ? "升级安装" : "安装";
            description.Text = upgrade ? "检测到已有忆桥。升级保留全部个人资料，请先从托盘退出旧管理台。" :
                                         "仅为当前用户安装，个人记忆单独保存在用户资料目录。";
            status.Text = "管理台默认每天向 GitHub 查询公开版本信息，可在设置中关闭。"
                + (upgrade ? "主库升级需独占，请先退出所有 MCP 宿主和旧版客户端。" : "安装后也可从开始菜单打开。");
        };
        path.TextChanged += delegate { showPlan(); };
        showPlan();
        browse.Click += delegate {
            using (var dialog = new FolderBrowserDialog { Description="选择已有忆桥目录，或选择新安装的父目录" })
                if (dialog.ShowDialog(this) == DialogResult.OK)
                    path.Text = File.Exists(Path.Combine(dialog.SelectedPath, "MemoBridge.exe"))
                        || File.Exists(Path.Combine(dialog.SelectedPath, "active.json"))
                        ? dialog.SelectedPath : Path.Combine(dialog.SelectedPath, "MemoBridge");
        };
        install.Click += async delegate {
            var target = path.Text;
            var desktop = shortcut.Checked;
            install.Enabled = browse.Enabled = shortcut.Enabled = launch.Enabled = false;
            working = true;
            status.Text = "正在解压程序…";
            try {
                await System.Threading.Tasks.Task.Run(() => Extract(target));
            } catch (Exception ex) {
                status.Text = "安装未完成";
                MessageBox.Show(this, ex.Message, Text);
                install.Enabled = browse.Enabled = shortcut.Enabled = launch.Enabled = true;
                return;
            } finally {
                working = false;
            }
            var entries = new List<string>();
            try { entries.Add("开始菜单\n" + Shortcuts.Create(target, Environment.GetFolderPath(Environment.SpecialFolder.Programs))); }
            catch (Exception ex) { entries.Add("开始菜单入口创建失败\n" + ex.Message); }
            if (desktop) {
                try { entries.Add("桌面\n" + Shortcuts.Desktop(target)); }
                catch (Exception ex) { entries.Add("桌面入口创建失败\n" + ex.Message); }
            }
            MessageBox.Show(this, "程序已安装，可双击以下程序或使用已核对的入口。\n"
                + Path.Combine(target, "MemoBridge.exe") + "\n\n" + String.Join("\n\n", entries), Text);
            if (launch.Checked) {
                try { using (InstallLayout.Start(Path.Combine(target, "MemoBridge.exe"), new string[0])) { } }
                catch (Exception ex) { MessageBox.Show(this, ex.Message, "请稍后从开始菜单打开忆桥"); }
            }
            Close();
        };
        FormClosing += (s, e) => { e.Cancel = working; };
    }

    internal static void Extract(string target, IList<string> options = null)
    {
        InstallLayout.Plain(target);
        options = options ?? new string[0];
        InstallLayout.CheckRoot(options, target);
        if (File.Exists(target)) throw new IOException("请选择安装目录。");
        var local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        foreach (string reserved in new [] { "MemHub", "MemHub-Control", "MemoBridge", "MemoBridge-Control" })
            if ((target + "\\").StartsWith(Path.Combine(local, reserved) + "\\", StringComparison.OrdinalIgnoreCase))
                throw new IOException("请将程序安装在用户资料目录以外。");
        string staging = target + ".install-" + Guid.NewGuid().ToString("N");
        try {
            using (var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("MemHub.zip"))
            using (var zip = new ZipArchive(stream, ZipArchiveMode.Read)) {
                zip.ExtractToDirectory(staging);
            }
            var doc = InstallLayout.Read(Path.Combine(staging, "active.json"));
            InstallLayout.CheckSchema(doc);
            string version = InstallLayout.Version(InstallLayout.Get(doc, "active"));
            InstallLayout.Verify(staging, version, null, true, true);
            InstallLayout.Verify(Path.Combine(staging, "versions", version), version, null, false, false);
            Directory.CreateDirectory(Path.Combine(staging, "staging"));
            if (!Directory.Exists(target)) Directory.Move(staging, target);
            else Upgrade(staging, target, version, options);
        } finally {
            if (Directory.Exists(staging)) Directory.Delete(staging, true);
        }
    }

    static void Upgrade(string staging, string target, string version, IList<string> options)
    {
        string pointer = InstallLayout.Plain(Path.Combine(target, "active.json"));
        string legacy = InstallLayout.Plain(Path.Combine(target, "MemoBridge.exe"));
        bool flat = !File.Exists(pointer) && File.Exists(legacy);
        if (flat) {
            var old = InstallLayout.Read(Path.Combine(target, "MANIFEST.json"));
            InstallLayout.CheckSchema(old, upgradeSource: true);
            var files = (Dictionary<string, object>)old["files"];
            foreach (string name in new[] {"MemoBridge.exe", "runtime/python.exe", "hub.py"})
                if (InstallLayout.Get(files, name) != InstallLayout.Hash(InstallLayout.Plain(Path.Combine(target, name.Replace('/', '\\')))))
                    throw new IOException("原安装文件已改动，请保留原目录，选择新位置。");
        } else if (!File.Exists(pointer) && Directory.GetFileSystemEntries(target).Length != 0) {
            throw new IOException("这里有其他文件，找不到可升级的忆桥。请选择空文件夹。");
        }
        using (InstallLayout.Lock(target)) {
            var dataKey = InstallLayout.CheckRoot(options, target);
            string active = null;
            if (File.Exists(pointer)) {
                // 安装器没有启动宿主时的参数，不能拿默认资料目录替未知根恢复版本。
                var doc = InstallLayout.Recover(target, options.Count == 0 ? null : dataKey);
                active = InstallLayout.Version(InstallLayout.Get(doc, "active"));
                string current = InstallLayout.Plain(Path.Combine(target, "versions", active));
                if (!File.Exists(InstallLayout.Plain(Path.Combine(current, "MANIFEST.json"))) ||
                    !File.Exists(InstallLayout.Plain(Path.Combine(current, "hub.py"))))
                    throw new IOException("找不到可升级的忆桥版本，请检查原安装位置。");
                InstallLayout.CheckSchema(InstallLayout.Read(Path.Combine(current, "MANIFEST.json")), true, upgradeSource: true);
                if (new Version(active.Substring(1)) > new Version(version.Substring(1)))
                    throw new IOException("当前版本更新，请保留现有安装。");
            }
            string folder = InstallLayout.Plain(Path.Combine(target, "versions", version));
            string next = Path.Combine(staging, "versions", version);
            Directory.CreateDirectory(InstallLayout.Plain(Path.Combine(target, "staging")));
            Directory.CreateDirectory(Path.GetDirectoryName(folder));
            bool placed = false;
            var installed = new List<string>();
            var replaced = new List<string>();
            try {
                if (Directory.Exists(folder)) {
                    InstallLayout.Verify(folder, version, InstallLayout.Hash(Path.Combine(next, "MANIFEST.json")), false, true);
                } else {
                    Directory.Move(next, folder);
                    placed = true;
                }
                foreach (string entry in InstallLayout.Entries) {
                    string from = Path.Combine(staging, entry);
                    string to = InstallLayout.Plain(Path.Combine(target, entry));
                    if (!File.Exists(to)) {
                        File.Move(from, to);
                        installed.Add(to);
                    } else if (InstallLayout.Hash(to) != InstallLayout.Hash(from)) {
                        if (flat && to != legacy) throw new IOException("安装入口与已有文件冲突，请更换目录。");
                        // 旧的扁平运行时原地保留，不移动外部宿主可能正在使用的 Python。
                        File.Copy(to, Path.Combine(staging, entry + ".old"));
                        InstallLayout.Publish(from, to);
                        replaced.Add(to);
                    }
                }
                if (active != version) InstallLayout.Switch(target, version, active);
            } catch {
                foreach (string to in replaced) InstallLayout.Publish(Path.Combine(staging, Path.GetFileName(to) + ".old"), to);
                foreach (string to in installed) File.Delete(to);
                if (placed) Directory.Move(folder, next);
                throw;
            }
        }
    }
}
