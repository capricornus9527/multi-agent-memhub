using System;
using System.IO;
using System.Windows.Forms;

internal static class Shim
{
    [STAThread]
    static int Main(string[] args)
    {
        try {
            string folder = Layout.Select(message => MessageBox.Show(message, "忆桥 · 版本回退"));
            using (Layout.Start(Path.Combine(folder, Layout.Window), args)) return 0;
        } catch (Exception ex) {
            MessageBox.Show(ex.Message, "忆桥启动失败", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
