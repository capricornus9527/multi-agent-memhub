using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Text.RegularExpressions;
using System.Threading;
using System.Windows.Forms;

internal static class Updater
{
    static int Main(string[] args)
    {
        args = Layout.NormalizeOptions(args);
        bool quiet = Array.IndexOf(args, "--quiet") >= 0;
        try {
            string stage = null, version = null, digest = null;
            int pid = 0;
            var launch = new List<string>();
            for (int i = 0; i < args.Length; i++) {
                switch (args[i]) {
                    case "--stage": stage = args[++i]; break;
                    case "--version": version = Layout.Version(args[++i]); break;
                    case "--digest": digest = args[++i]; break;
                    case "--wait": pid = int.Parse(args[++i]); break;
                    case "--root": launch.Add("--root"); launch.Add(Layout.Plain(args[++i])); break;
                    case "--local-app-data": launch.Add("--local-app-data"); launch.Add(Layout.Plain(args[++i])); break;
                    case "--tray": launch.Add("--tray"); break;
                    case "--no-pet": launch.Add("--no-pet"); break;
                    case "--quiet": break;
                    default: throw new ArgumentException("更新参数无效。");
                }
            }
            if (pid < 0 || !Regex.IsMatch(digest ?? "", @"\A[0-9a-f]{64}\z"))
                throw new InvalidDataException("缺少已经核实的清单摘要。");
            var dir = new DirectoryInfo(Layout.Plain(stage));
            string staging = Path.Combine(Layout.Home, "staging");
            if (dir.Name != Layout.Version(version) || dir.Parent.Name != "versions"
                || !Regex.IsMatch(dir.Parent.Parent.Name, @"\A[0-9a-f]{32}\z")
                || !String.Equals(dir.Parent.Parent.Parent.FullName, staging, StringComparison.OrdinalIgnoreCase))
                throw new IOException("请使用当前安装的独立暂存区。");

            if (pid != 0) {
                Process window = null;
                try { window = Process.GetProcessById(pid); }
                catch (ArgumentException) { } // 窗口已经退出。
                if (window != null) using (window) {
                    if (!window.WaitForExit(90000)) throw new IOException("管理台仍在保存，未切换版本。请稍后重试。");
                }
            }
            using (Layout.Lock(Layout.Home)) {
                Apply(stage, version, digest, launch);
            }
            // 仅清除本次已取空的两级暂存目录。
            try { dir.Parent.Delete(); dir.Parent.Parent.Delete(); } catch (IOException) { }
            return 0;
        } catch (Exception ex) {
            if (quiet) Console.Error.WriteLine(ex.Message);
            else MessageBox.Show("切换版本失败。\n" + ex.Message, "忆桥更新未完成", MessageBoxButtons.OK, MessageBoxIcon.Warning);
            return 1;
        }
    }

    static void Apply(string stage, string version, string digest, List<string> launch)
    {
        // 在恢复旧指针、移动目录前先排除需要专用 Setup 的包。
        string dataKey = Layout.CheckRoot(launch);
        string target = Layout.Plain(Path.Combine(Layout.Home, "versions", version));
        bool reuse = Directory.Exists(target);
        bool staged = Directory.Exists(stage);
        if (reuse) Layout.Verify(target, version, digest, false, true);
        if (!reuse || staged) Layout.Verify(stage, version, digest, false, true);

        var doc = Layout.Recover(Layout.Home, dataKey);
        string active = Layout.Version(Layout.Get(doc, "active"));
        string previous = Layout.Get(doc, "previous");
        string source = Layout.CheckedVersion(active);
        if (previous != null) Layout.Version(previous);
        var next = new Version(version.Substring(1));
        var current = new Version(active.Substring(1));
        if (next.Major != current.Major || next <= current)
            throw new InvalidDataException("不支持降级、重复安装或跨主版本自动迁移。");

        // 上轮可能在移动目录后、写指针前中止。只接受与本次发布逐文件一致的目录。
        if (!reuse) Directory.Move(stage, target);
        else if (staged) Directory.Delete(stage, true);
        bool switched = false;
        try {
            Layout.CheckRoot(launch);
            Layout.Switch(Layout.Home, version, active, dataKey, previous);
            switched = true;
            CheckStartup(target, launch);
            Layout.CheckRoot(launch);
            Layout.Confirm(Layout.Home, version, active);
        } catch (Exception ex) {
            if (switched) {
                Layout.CheckRoot(launch);
                Layout.Recover(Layout.Home, dataKey);
            }
            if (!reuse) {
                try { Directory.Move(target, stage); } catch (IOException) { }
            }
            if (switched) {
                using (Layout.Start(Path.Combine(source, Layout.Window), launch)) { }
            }
            throw new IOException("新版启动未通过，已恢复 " + active + "。\n" + ex.Message, ex);
        }
    }

    static void CheckStartup(string folder, List<string> options)
    {
        string nonce = Guid.NewGuid().ToString("N");
        var args = new List<string>(options) { "--health", nonce };
        using (var ready = new EventWaitHandle(false, EventResetMode.ManualReset, @"Local\MemoBridge-Ready-" + nonce))
        using (var abort = new EventWaitHandle(false, EventResetMode.ManualReset, @"Local\MemoBridge-Abort-" + nonce))
        using (var child = Layout.Start(Path.Combine(folder, Layout.Window), args)) {
            var elapsed = Stopwatch.StartNew();
            while (!child.HasExited && elapsed.Elapsed < TimeSpan.FromSeconds(60)) {
                if (ready.WaitOne(200) && !child.HasExited) return;
            }
            abort.Set();
            child.WaitForExit(40000);
            throw new IOException("管理台未能正常载入。");
        }
    }
}
