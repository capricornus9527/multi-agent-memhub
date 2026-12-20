using System;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Windows.Forms;

// 两个独立 EXE 都没有外置的 .NET Framework WinForms 高 DPI 配置。
// 按窗口实际 DPI 缩放 96 DPI 布局，网页的像素比由 WebView2 自己处理。
internal class DpiForm : Form
{
    const int WM_DPICHANGED = 0x02E0;
    [DllImport("user32.dll")] static extern int GetDpiForWindow(IntPtr hwnd);
    [StructLayout(LayoutKind.Sequential)]
    struct RECT { public int Left, Top, Right, Bottom; }

    int dpi;
    Size initial, minimum;

    protected DpiForm()
    {
        AutoScaleMode = AutoScaleMode.None;
    }

    protected override void OnLoad(EventArgs e)
    {
        initial = Size;
        minimum = MinimumSize;
        int current;
        try { current = GetDpiForWindow(Handle); }
        catch (EntryPointNotFoundException) {
            using (var graphics = CreateGraphics()) current = (int)graphics.DpiX;
        }
        ApplyDpi(current, Rectangle.Empty);
        base.OnLoad(e);
    }

    protected override void WndProc(ref Message m)
    {
        if (m.Msg == WM_DPICHANGED && dpi != 0) {
            var rect = (RECT)Marshal.PtrToStructure(m.LParam, typeof(RECT));
            ApplyDpi(m.WParam.ToInt32() & 0xffff, Rectangle.FromLTRB(rect.Left, rect.Top, rect.Right, rect.Bottom));
            m.Result = IntPtr.Zero;
            return;
        }
        base.WndProc(ref m);
    }

    void ApplyDpi(int current, Rectangle suggested)
    {
        float factor = (float)current / (dpi == 0 ? 96 : dpi);
        dpi = current;
        if (factor != 1) Scale(new SizeF(factor, factor));
        var area = (suggested.IsEmpty ? Screen.FromControl(this) : Screen.FromRectangle(suggested)).WorkingArea;
        if (!minimum.IsEmpty) {
            MinimumSize = Fit(minimum, area);
            if (suggested.IsEmpty) Size = Fit(initial, area);
        }
        if (suggested.IsEmpty) CenterToScreen();
        else Bounds = suggested;
    }

    Size Fit(Size logical, Rectangle area)
    {
        return new Size(Math.Min(area.Width, (logical.Width * dpi + 48) / 96),
                        Math.Min(area.Height, (logical.Height * dpi + 48) / 96));
    }
}
