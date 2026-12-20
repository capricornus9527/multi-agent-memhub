using System;
using System.Collections.Generic;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Windows.Forms;

internal sealed class Setup : DpiForm
{
    [STAThread]
    static void Main()
    {
        Application.EnableVisualStyles();
        Application.Run(new Setup());
    }

    private Setup()
    {
        Text = "安装忆桥 MemoBridge";
        Icon = Icon.ExtractAssociatedIcon(Assembly.GetExecutingAssembly().Location);
        StartPosition = FormStartPosition.CenterScreen;
        FormBorderStyle = FormBorderStyle.FixedDialog;
        MaximizeBox = false;
        ClientSize = new Size(546, 258);
        Font = SystemFonts.MessageBoxFont;
        var title = new Label { Left=24, Top=20, AutoSize=true, Text="忆桥 MemoBridge  ·  私人记忆中枢",
            Font = new Font(Font.FontFamily, 15, FontStyle.Bold) };
        var description = new Label { Left=25, Top=65, AutoSize=true, Text="为当前用户安装到新文件夹，个人记忆保存在独立的用户目录。" };
        var path = new TextBox { Left=25, Top=98, Width=408, ReadOnly=true,
            Text=Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), @"Programs\MemoBridge") };
        var browse = new Button { Left=444, Top=96, Width=76, Height=27, Text="更改…" };
        var shortcut = new CheckBox { Left=25, Top=140, Checked=true, AutoSize=true, Text="同时创建桌面快捷方式" };
        var status = new Label { Left=25, Top=206, Width=344, Height=46, Text="安装后也可从开始菜单打开。" };
        var install = new Button { Left=405, Top=195, Text="安装", Width=115, Height=36 };
        bool working = false;
        Controls.AddRange(new Control[] { title, description, path, browse, shortcut, status, install });
        browse.Click += delegate {
            using (var dialog = new FolderBrowserDialog { Description="选择父目录，将新建 MemoBridge 文件夹" })
                if (dialog.ShowDialog(this) == DialogResult.OK)
                    path.Text = Path.Combine(dialog.SelectedPath, "MemoBridge");
        };
        install.Click += async delegate {
            var target = path.Text;
            var desktop = shortcut.Checked;
            install.Enabled = browse.Enabled = shortcut.Enabled = false;
            working = true;
            status.Text = "正在解压程序…";
            try {
                await System.Threading.Tasks.Task.Run(() => Extract(target));
            } catch (Exception ex) {
                status.Text = "安装未完成";
                MessageBox.Show(this, ex.Message, Text);
                install.Enabled = browse.Enabled = shortcut.Enabled = true;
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
            Close();
        };
        FormClosing += (s, e) => { e.Cancel = working; };
    }

    internal static void Extract(string target)
    {
        if (Directory.Exists(target) || File.Exists(target))
            throw new IOException("目标已存在。请选择其他安装位置，原目录和资料不会被覆盖。");
        var local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        foreach (string reserved in new [] { "MemHub", "MemHub-Control", "MemoBridge", "MemoBridge-Control" })
            if ((target + "\\").StartsWith(Path.Combine(local, reserved) + "\\", StringComparison.OrdinalIgnoreCase))
                throw new IOException("请将程序安装在用户资料目录以外。");
        string staging = target + ".install-" + Guid.NewGuid().ToString("N");
        using (var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream("MemHub.zip"))
        using (var zip = new ZipArchive(stream, ZipArchiveMode.Read)) {
            zip.ExtractToDirectory(staging);
        }
        Directory.Move(staging, target);
    }
}
