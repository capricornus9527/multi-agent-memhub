using System;
using System.IO;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Text;

internal static class McpShim
{
    static int Main(string[] args)
    {
        try {
            args = Layout.NormalizeOptions(args);
            string folder = Layout.Select(Console.Error.WriteLine);
            var command = new List<string> { "-B", "-u", "-X", "utf8", Path.Combine(folder, "hub.py") };
            var options = new List<string>();
            for (int i = 0; i < args.Length; i++) {
                if (args[i] == "--root" && i + 1 < args.Length) {
                    command.Add(args[i]);
                    command.Add(args[++i]);
                } else if (args[i] == "--isolated") command.Add(args[i]);
                else options.Add(args[i]);
            }
            command.Add("mcp");
            command.AddRange(options);
            return Forward(Path.Combine(folder, @"runtime\python.exe"), command);
        } catch (Exception ex) {
            Console.Error.WriteLine("MemoBridge MCP: " + ex.Message);
            return 1;
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    struct Startup {
        public int size;
        public IntPtr reserved, desktop, title;
        public int x, y, width, height, cols, rows, fill, flags;
        public short show, count;
        public IntPtr data, input, output, error;
    }
    [StructLayout(LayoutKind.Sequential)]
    struct Child {
        public IntPtr process, thread;
        public int pid, tid;
    }
    [DllImport("kernel32.dll")] static extern IntPtr GetStdHandle(int id);
    [DllImport("kernel32.dll", SetLastError=true)] static extern bool SetHandleInformation(IntPtr file, int mask, int flags);
    [DllImport("kernel32.dll", CharSet=CharSet.Unicode, SetLastError=true)]
    static extern bool CreateProcess(string exe, StringBuilder args, IntPtr process, IntPtr thread, bool inherit,
        uint flags, IntPtr env, string cwd, ref Startup start, out Child child);
    [DllImport("kernel32.dll")] static extern uint WaitForSingleObject(IntPtr handle, uint timeout);
    [DllImport("kernel32.dll")] static extern bool GetExitCodeProcess(IntPtr process, out int code);
    [DllImport("kernel32.dll")] static extern bool CloseHandle(IntPtr handle);

    static IntPtr Pipe(int id)
    {
        IntPtr handle = GetStdHandle(id);
        if (handle != IntPtr.Zero && handle != new IntPtr(-1) && !SetHandleInformation(handle, 1, 1))
            throw new System.ComponentModel.Win32Exception();
        return handle;
    }

    static int Forward(string exe, List<string> command)
    {
        // CREATE_NO_WINDOW 下必须显式使用 STARTF_USESTDHANDLES。直接继承管道和宿主 CWD。
        var startup = new Startup {size=Marshal.SizeOf(typeof(Startup)), flags=0x100,
            input=Pipe(-10), output=Pipe(-11), error=Pipe(-12)};
        command.Insert(0, exe);
        Child child;
        if (!CreateProcess(exe, new StringBuilder(Layout.Args(command)), IntPtr.Zero, IntPtr.Zero, true,
                           0x08000000, IntPtr.Zero, null, ref startup, out child))
            throw new System.ComponentModel.Win32Exception();
        CloseHandle(child.thread);
        try {
            int code;
            if (WaitForSingleObject(child.process, UInt32.MaxValue) != 0 || !GetExitCodeProcess(child.process, out code))
                throw new IOException("无法确认 MCP 进程的退出状态。");
            return code;
        } finally { CloseHandle(child.process); }
    }
}
