using System;
using System.IO;
using System.Runtime.InteropServices;

internal static class Shortcuts
{
    public static string Desktop(string folder, string arguments = "")
    {
        return Create(folder, Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory), arguments);
    }

    public static string Create(string folder, string destination, string arguments = "")
    {
        if (!Directory.Exists(destination)) throw new DirectoryNotFoundException("找不到快捷方式目标文件夹");
        string exe = Path.GetFullPath(Path.Combine(folder, "MemoBridge.exe"));
        string workingDirectory = Path.GetDirectoryName(exe);
        if (!File.Exists(exe)) throw new FileNotFoundException("缺少 MemoBridge.exe，请核对安装位置后重建入口。");
        object shell = Activator.CreateInstance(Type.GetTypeFromProgID("WScript.Shell", true));
        string original = "";
        foreach (string path in Directory.EnumerateFiles(destination, "MemHub*.lnk")) {
            if (!System.Text.RegularExpressions.Regex.IsMatch(Path.GetFileName(path),
                    @"^MemHub( \([0-9]+\))?\.lnk$", System.Text.RegularExpressions.RegexOptions.IgnoreCase)) continue;
            string details;
            // 只展示旧名称入口的实际属性，不按名称认领、改指或启动。
            Matches(shell, path, exe, arguments, workingDirectory, out details);
            original += "\n\n已保留旧名称入口（来源未确认）\n" + details;
        }
        for (int number = 1; ; number++) {
            string name = number == 1 ? "MemoBridge.lnk" : "MemoBridge (" + number + ").lnk";
            string path = Path.Combine(destination, name);
            string existing;
            if (File.Exists(path) || Directory.Exists(path)) {
                if (Matches(shell, path, exe, arguments, workingDirectory, out existing))
                    return "已核对入口\n" + existing + original;
                if (number == 1) original += "\n\n已保留原入口\n" + existing;
                continue;
            }

            string staging = Path.Combine(destination, ".memhub-" + Guid.NewGuid().ToString("N") + ".lnk");
            try {
                dynamic link = ((dynamic)shell).CreateShortcut(staging);
                link.TargetPath = exe;
                link.Arguments = arguments;
                link.WorkingDirectory = workingDirectory;
                link.IconLocation = exe + ",0";
                link.Save();
                string details;
                if (!Matches(shell, staging, exe, arguments, workingDirectory, out details))
                    throw new IOException("快捷方式写入后的目标、参数或属性与预期不符。\n" + details);

                try { File.Move(staging, path); }
                catch (IOException) {
                    if (!File.Exists(path) && !Directory.Exists(path)) throw;
                    number--;
                    continue;
                }

                if (!Matches(shell, path, exe, arguments, workingDirectory, out details))
                    throw new IOException("快捷方式发布后回读失败，请核对入口。\n" + details);
                return "已创建入口\n" + details + original;
            } finally {
                File.Delete(staging);
            }
        }
    }

    private static bool Matches(object shell, string path, string exe, string arguments, string workingDirectory,
                                out string details)
    {
        details = path + "\n无法读取入口属性。";
        if (!File.Exists(path)) return false;
        try {
            dynamic link = ((dynamic)shell).CreateShortcut(path);
            string target = link.TargetPath, args = link.Arguments, directory = link.WorkingDirectory;
            string icon = link.IconLocation;
            int comma = icon.LastIndexOf(',');
            details = path + "\n目标：" + target + "\n参数：" + (args == "" ? "（无）" : args)
                + "\n工作目录：" + directory + "\n图标：" + icon;
            return String.Equals(target, exe, StringComparison.OrdinalIgnoreCase) && args == arguments
                && String.Equals(directory, workingDirectory, StringComparison.OrdinalIgnoreCase)
                && comma >= 0 && icon.Substring(comma + 1).Trim() == "0"
                && String.Equals(icon.Substring(0, comma), exe, StringComparison.OrdinalIgnoreCase)
                && link.Description == "" && link.Hotkey == "" && link.WindowStyle == 1;
        } catch (COMException) {
            return false;
        }
    }
}
