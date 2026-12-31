using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Runtime.InteropServices;
using System.Security.Cryptography;
using System.Text;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;

// 三个入口和安装器共用同一套路径、版本与清单规则。目录切换仅替换小型指针文件。
internal static class Layout
{
    internal static readonly string Home = Path.GetDirectoryName(Assembly.GetExecutingAssembly().Location);
    internal const string Window = "MemoBridgeWindow.exe";
    internal static readonly string[] Entries = {"MemoBridge.exe", "MemoBridgeMcp.exe", "MemoBridgeUpdater.exe"};
    internal static readonly string[] Required = {Window, "runtime/python.exe", "hub.py"};
    static readonly JavaScriptSerializer Json = new JavaScriptSerializer { MaxJsonLength = 8388608, RecursionLimit = 12 };

    internal static string Version(string value)
    {
        if (value == null || !Regex.IsMatch(value, @"\Av(?:0|[1-9][0-9]{0,8})(?:\.(?:0|[1-9][0-9]{0,8})){2}\z"))
            throw new InvalidDataException("无效的版本号");
        return value;
    }

    internal static string Plain(string path)
    {
        if (!Path.IsPathRooted(path) || path.Length < 4 || path[1] != ':' || path[2] != '\\'
            || path.IndexOf(':', 2) >= 0 || Path.GetFullPath(path) != path)
            throw new IOException("请使用本机绝对路径。");
        string part = Path.GetPathRoot(path);
        foreach (string name in path.Substring(part.Length).Split('\\')) {
            if (name == "" || name.EndsWith(" ") || name.EndsWith("."))
                throw new IOException("目录名称无效。");
            part = Path.Combine(part, name);
            try {
                if ((File.GetAttributes(part) & FileAttributes.ReparsePoint) != 0)
                    throw new IOException("程序路径中不允许链接或联接目录。");
            } catch (FileNotFoundException) { break; }
              catch (DirectoryNotFoundException) { break; }
        }
        return path;
    }

    internal static string Hash(string path)
    {
        using (var input = File.OpenRead(path))
        using (var hash = SHA256.Create())
            return BitConverter.ToString(hash.ComputeHash(input)).Replace("-", "").ToLowerInvariant();
    }

    internal static Dictionary<string, object> Read(string path)
    {
        if (new FileInfo(Plain(path)).Length > 8388608) throw new InvalidDataException("清单过大。");
        var doc = Json.Deserialize<Dictionary<string, object>>(File.ReadAllText(path, Encoding.UTF8));
        if (doc == null) throw new InvalidDataException("无效的程序清单。");
        return doc;
    }

    internal static string Get(Dictionary<string, object> doc, string key)
    {
        object value;
        return doc.TryGetValue(key, out value) ? value as string : null;
    }

    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool MoveFileEx(string source, string target, uint flags);

    internal static void Publish(string source, string target)
    {
        // 仅同卷原子重命名，禁止跨卷复制回退，也不请求 ReplaceFile 的 ACL 合并权限。
        if (!MoveFileEx(source, target, 0x1 | 0x8))
            throw new System.ComponentModel.Win32Exception(Marshal.GetLastWin32Error());
    }

    internal static void Atomic(string path, object value)
    {
        Plain(path);
        string temp = path + "." + Guid.NewGuid().ToString("N");
        try {
            var bytes = Encoding.UTF8.GetBytes(Json.Serialize(value));
            using (var file = new FileStream(temp, FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                file.Write(bytes, 0, bytes.Length);
                file.Flush(true);
            }
            Publish(temp, path);
        } finally { File.Delete(temp); }
    }

    internal static void Switch(string root, string active, string previous,
                                string pendingRoot = null, string rollbackPrevious = null)
    {
        // 独立保留上次可用版本号，active.json 丢失或被截断时也可解析。
        Atomic(Path.Combine(root, "previous.json"), new { previous = previous });
        if (pendingRoot != null) {
            Atomic(Path.Combine(root, "active.json"), new { active = Version(active), previous = Version(previous),
                   pending_health = true, pending_root = pendingRoot, rollback_previous = rollbackPrevious });
        } else Confirm(root, active, previous);
    }

    internal static void Confirm(string root, string active, string previous)
    {
        Atomic(Path.Combine(root, "active.json"), new { active = Version(active), previous = previous });
    }

    static bool Pending(Dictionary<string, object> doc)
    {
        object value;
        return doc.TryGetValue("pending_health", out value) && !Object.Equals(value, false);
    }

    // 入口只核对兼容声明。数据库迁移由 Python 宿主取得独占登记后执行。
    const int SchemaVersion = 6;
    sealed class RecoveryBlocked : IOException
    {
        internal RecoveryBlocked(string message) : base(message) {}
    }

    internal static void CheckSchema(Dictionary<string, object> doc, bool manifest = false, bool upgradeSource = false)
    {
        object lo, hi, schema, archive, required, exclusive;
        doc.TryGetValue("data_schema_min", out lo);
        doc.TryGetValue("data_schema_max", out hi);
        bool hasSchema = doc.TryGetValue("schema_version", out schema);
        bool hasArchive = doc.TryGetValue("archive_schema_version", out archive);
        bool hasRequired = doc.TryGetValue("requires_exclusive_upgrade", out required);
        bool hasExclusive = doc.TryGetValue("exclusive_migration", out exclusive);
        bool bounded = manifest || doc.ContainsKey("data_schema_min") || doc.ContainsKey("data_schema_max");
        // 仅在安装器识别旧安装、或检查待升级数据根时接受 v5。绝不当作回退目标。
        bool legacy = upgradeSource && Object.Equals(hasSchema ? schema : lo, 5);
        int version = legacy ? 5 : SchemaVersion;
        if (Object.Equals(exclusive, true) || (archive is int && (int)archive > 1)
            || (schema is int && (int)schema != version) || (lo is int && (int)lo != version)
            || (Object.Equals(required, true) && (legacy || (!bounded && !hasSchema))))
            throw new RecoveryBlocked("EXCLUSIVE_MIGRATION：请退出全部客户端，用支持目标数据版本的 Setup 独占数据根，核验成对的程序和数据恢复点。禁止仅切回 v5 程序。");
        if ((hasSchema && !Object.Equals(schema, version)) || (hasArchive && !Object.Equals(archive, 1))
            || ((bounded || hasRequired) && !Object.Equals(required, !legacy))
            || (hasExclusive && !Object.Equals(exclusive, false))
            || (bounded && (!Object.Equals(lo, version) || !Object.Equals(hi, version))))
            throw new RecoveryBlocked("EXCLUSIVE_MIGRATION：数据结构声明无效，请使用正式安装包。");
    }

    // 预检、MCP 和管理台收到相同的参数。路径本身允许包含等号。
    internal static string[] NormalizeOptions(IEnumerable<string> args)
    {
        var result = new List<string>();
        foreach (var arg in args) {
            int eq = arg.IndexOf('=');
            if (arg.StartsWith("--root=", StringComparison.Ordinal)
                || arg.StartsWith("--local-app-data=", StringComparison.Ordinal)
                || arg.StartsWith("--extract=", StringComparison.Ordinal)) {
                result.Add(arg.Substring(0, eq));
                result.Add(arg.Substring(eq + 1));
            } else result.Add(arg);
        }
        return result.ToArray();
    }

    // 只读核验，并返回与 Python 协调目录一致的根身份。隔离夹具交由 Python 校验。
    internal static string CheckRoot(IList<string> args, string target = null)
    {
        string root = null, local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
        for (int i = 0; i < args.Count; ++i) {
            if (args[i] == "--isolated") return null;
            if (args[i] != "--root" && args[i] != "--local-app-data") continue;
            if (i + 1 == args.Count) throw new IOException("数据目录参数缺少值。");
            string path = Plain(args[i+1].TrimEnd('\\'));
            if (File.Exists(path)) throw new IOException("数据路径必须为目录。");
            if (args[i++] == "--root") root = path;
            else local = path;
        }
        if (String.IsNullOrEmpty(local) && root == null) throw new IOException("缺少数据根。");
        root = Plain((root ?? Path.Combine(local, "MemHub")).TrimEnd('\\'));
        if (target != null && ((target + "\\").StartsWith(root + "\\", StringComparison.OrdinalIgnoreCase)
                            || (root + "\\").StartsWith(target + "\\", StringComparison.OrdinalIgnoreCase)))
            throw new IOException("请将程序与用户资料安装在互相独立的目录。");
        string layout = Plain(Path.Combine(root, @"data\installation.json"));
        if (File.Exists(layout)) CheckSchema(Read(layout), upgradeSource: true);
        using (var hash = SHA256.Create()) {
            var key = BitConverter.ToString(hash.ComputeHash(Encoding.UTF8.GetBytes(root.ToLowerInvariant())))
                                  .Replace("-", "").ToLowerInvariant();
            var parents = new HashSet<string>(StringComparer.OrdinalIgnoreCase) { Path.GetDirectoryName(root) };
            if (!String.IsNullOrEmpty(local)) parents.Add(local);
            foreach (string parent in parents) {
                string journal = Plain(Path.Combine(parent, "MemHub-Control", key + ".json"));
                if (File.Exists(journal)) CheckSchema(Read(journal));
            }
            return key;
        }
    }

    static void CheckPending(string root, Dictionary<string, object> doc, string dataKey)
    {
        string path = Plain(Path.Combine(root, "versions", Version(Get(doc, "active")), "MANIFEST.json"));
        if (File.Exists(path)) CheckSchema(Read(path));
        if (dataKey == null || (doc.ContainsKey("pending_root") && Get(doc, "pending_root") != dataKey))
            throw new RecoveryBlocked("DATA_ROOT_REQUIRED：无法确认待恢复版本的数据根。请用原来的 --root 或 --local-app-data 核验后重试。");
    }

    // 仅在持有更新锁时调用。锁内重读，避免撤销刚刚完成健康检查的切换。
    internal static Dictionary<string, object> Recover(string root, string dataKey)
    {
        string path = Path.Combine(root, "active.json");
        var doc = Read(path);
        CheckSchema(doc);
        if (!Pending(doc)) return doc;
        CheckPending(root, doc, dataKey);
        string stable = Version(Get(doc, "previous"));
        string previous = Get(doc, "rollback_previous");
        if (previous != null) Version(previous);
        Verify(Plain(Path.Combine(root, "versions", stable)), stable, null, false, false);
        Switch(root, stable, previous);
        return Read(path);
    }

    internal static FileStream Lock(string root)
    {
        return new FileStream(Plain(Path.Combine(root, ".update.lock")), FileMode.OpenOrCreate,
                              FileAccess.ReadWrite, FileShare.None);
    }

    static void CheckFile(string folder, Dictionary<string, object> files, string name)
    {
        string digest = Get(files, name);
        if (digest == null || Hash(Plain(Path.Combine(folder, name.Replace('/', '\\')))) != digest)
            throw new InvalidDataException("程序文件缺失或摘要不符：" + name);
    }

    static IEnumerable<string> Walk(string dir)
    {
        foreach (string path in Directory.EnumerateFileSystemEntries(dir)) {
            var attributes = File.GetAttributes(path);
            if ((attributes & FileAttributes.ReparsePoint) != 0)
                throw new IOException("版本内不允许链接或联接目录。");
            if ((attributes & FileAttributes.Directory) == 0) yield return path;
            else foreach (string file in Walk(path)) yield return file;
        }
    }

    internal static void Verify(string folder, string version, string expected, bool bundle, bool full)
    {
        string path = Plain(Path.Combine(folder, "MANIFEST.json"));
        if (expected != null && Hash(path) != expected) throw new InvalidDataException("清单摘要不符。");
        var doc = Read(path);
        CheckSchema(doc, true);
        if (Get(doc, "version") != Version(version) || Get(doc, "channel") != "stable")
            throw new InvalidDataException("版本或数据结构不兼容，请使用正式安装包。");
        var files = (Dictionary<string, object>)doc["files"];
        foreach (string name in bundle ? Entries : Required) CheckFile(folder, files, name);
        if (!full) return;
        int count = 0;
        foreach (string file in Walk(folder)) {
            if (file == path) continue;
            string name = file.Substring(folder.Length + 1).Replace('\\', '/');
            if (Get(files, name) != Hash(file)) throw new InvalidDataException("文件校验失败：" + name);
            count++;
        }
        if (count != files.Count) throw new InvalidDataException("清单与文件数量不符。");
    }

    internal static string Select(Action<string> warn)
    {
        string dataKey = CheckRoot(NormalizeOptions(Environment.GetCommandLineArgs()));
        string previous = null;
        try {
            var doc = Read(Path.Combine(Home, "active.json"));
            CheckSchema(doc);
            previous = Get(doc, "previous");
            if (Pending(doc)) {
                CheckPending(Home, doc, dataKey);
                FileStream guard;
                try { guard = Lock(Home); }
                catch (IOException) { return CheckedVersion(previous); } // 更新器仍在核验，不改指针。
                using (guard) doc = Recover(Home, dataKey);
                previous = Get(doc, "previous");
            }
            return CheckedVersion(Get(doc, "active"));
        } catch (RecoveryBlocked) { throw; }
        catch (Exception ex) {
            if (dataKey == null) throw;
            if (previous == null && File.Exists(Path.Combine(Home, "previous.json"))) {
                var info = Read(Path.Combine(Home, "previous.json"));
                CheckSchema(info);
                previous = Get(info, "previous");
            }
            if (previous == null) throw new IOException("活动版本不可用，且无回退版本，请重新安装。\n" + ex.Message);
            string fallback = CheckedVersion(previous);
            warn("活动版本无法使用，已改用上一个稳定版本 " + previous + "。请运行安装程序修复。\n" + ex.Message);
            return fallback;
        }
    }

    internal static string CheckedVersion(string version)
    {
        string folder = Plain(Path.Combine(Home, "versions", Version(version)));
        Verify(folder, version, null, false, false);
        return folder;
    }

    // 与 Windows CommandLineToArgvW 约定一致，保留空项、引号和末尾反斜杠。
    internal static string Args(IEnumerable<string> args)
    {
        var result = new StringBuilder();
        foreach (string arg in args) {
            if (result.Length != 0) result.Append(' ');
            result.Append('"');
            int slash = 0;
            foreach (char c in arg) {
                if (c == '\\') { slash++; continue; }
                result.Append('\\', c == '"' ? 2 * slash + 1 : slash);
                result.Append(c);
                slash = 0;
            }
            result.Append('\\', 2 * slash).Append('"');
        }
        return result.ToString();
    }

    internal static Process Start(string file, IEnumerable<string> args)
    {
        return Process.Start(new ProcessStartInfo(Plain(file), Args(NormalizeOptions(args))) {
            WorkingDirectory = Home, UseShellExecute = false, CreateNoWindow = true
        });
    }
}
