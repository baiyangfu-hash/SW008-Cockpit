using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using System.Windows;
using System.Windows.Automation;
using System.Windows.Forms;

// Read UIA RawView, including nodes omitted by ControlView. Only touch the
// synthetic window passed by the desktop fixture. No polling or OCR.
internal static class RowProbe {
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] static extern bool IsIconic(IntPtr h);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr h);
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern bool ShowWindow(IntPtr h, int command);
    [DllImport("user32.dll")] static extern uint GetDpiForWindow(IntPtr h);

    [DllImport("user32.dll")] static extern bool MoveWindow(IntPtr h, int x, int y, int width, int height, bool repaint);
    [DllImport("user32.dll")] static extern IntPtr SendMessage(IntPtr h, uint message, IntPtr w, IntPtr l);

    static void Wheel(IntPtr h, int delta) {
        // Screen coordinate inside the Flickable, above input fields, at either scroll position.
        var location = (IntPtr)((115 << 16) | 45);
        for (int i = 0; i < 24; i++)
            SendMessage(h, 0x020A, (IntPtr)(delta << 16), location);
        Thread.Sleep(800);
    }

    static void ScrollContrast(IntPtr h, int pid, string prefix) {
        if (!MoveWindow(h, 0, 0, 930, 630, true)) throw new InvalidOperationException("Resize failed");
        var root = AutomationElement.FromHandle(h);
        var options = root.FindFirst(TreeScope.Descendants,
            new PropertyCondition(AutomationElement.NameProperty, "补充材料或办理方式"));
        if (options == null) throw new InvalidOperationException("Missing form options");
        ((TogglePattern)options.GetCurrentPattern(TogglePattern.Pattern)).Toggle();
        Thread.Sleep(300);
        Wheel(h, -120);
        Capture(h, pid, prefix + "-scrolled-in.json");
        TrialDesktop.Snapshot(h, prefix + "-scrolled-in");
        Wheel(h, 120);
        Capture(h, pid, prefix + "-scrolled-out.json");
        TrialDesktop.Snapshot(h, prefix + "-scrolled-out");
    }

    static double[] Bounds(Rect r) {
        return r.IsEmpty ? null : new double[] { r.X, r.Y, r.Width, r.Height };
    }

    static bool Hit(AutomationElement e, Rect r, double dy) {
        if (r.Width < 2 || r.Height < 2) return false;
        var pt = new Point(r.X + Math.Min(10, r.Width / 2), r.Y + dy * r.Height);
        var hit = AutomationElement.FromPoint(pt);
        return hit != null && Automation.Compare(e, hit);
    }

    static void Walk(AutomationElement parent, int index, int depth, List<object> rows) {
        if (depth > 128 || rows.Count > 5000) throw new InvalidOperationException("UIA tree budget exceeded");
        var walker = TreeWalker.RawViewWalker;
        for (var e = walker.GetFirstChild(parent); e != null; e = walker.GetNextSibling(e)) {
            var info = e.Current;
            Rect r = info.BoundingRectangle;
            bool candidate = info.AutomationId.EndsWith("savedPlanningDraftRow", StringComparison.Ordinal)
                || info.Name.Contains("REQ-COCKPIT-");
            bool hit = candidate && !info.IsOffscreen && !r.IsEmpty && Hit(e, r, .25) && Hit(e, r, .75);
            int i = rows.Count;
            rows.Add(new { parent = index, id = info.AutomationId, name = info.Name,
                role = info.ControlType.ProgrammaticName, pid = info.ProcessId, offscreen = info.IsOffscreen,
                invokable = e.GetSupportedPatterns().Contains(InvokePattern.Pattern),
                bounds = Bounds(r), hit = hit });
            Walk(e, i, depth + 1, rows);
        }
    }

    static void Capture(IntPtr h, int pid, string path) {
        var root = AutomationElement.FromHandle(h);
        var rows = new List<object>();
        Walk(root, -1, 0, rows);
        var screen = Screen.FromHandle(h).Bounds;
        var data = new { pid = pid, hwnd = h.ToInt64(), title = root.Current.Name,
            visible = IsWindowVisible(h), minimized = IsIconic(h), foreground = GetForegroundWindow() == h,
            dpi = GetDpiForWindow(h), window = Bounds(root.Current.BoundingRectangle),
            screen = new int[] {screen.X, screen.Y, screen.Width, screen.Height}, nodes = rows };
        File.WriteAllText(path, new JavaScriptSerializer().Serialize(data), new UTF8Encoding(false));
    }

    [STAThread]
    static int Main(string[] args) {
        try {
            SetProcessDPIAware();
            int pid = int.Parse(args[0]);
            var h = Process.GetProcessById(pid).MainWindowHandle;
            if (h == IntPtr.Zero || IsIconic(h)) throw new InvalidOperationException("Missing open window");
            Capture(h, pid, args[1] + "-raw.json");
            try {
                ShowWindow(h, 6);
                if (!IsIconic(h)) throw new InvalidOperationException("Minimized control missing");
                Capture(h, pid, args[1] + "-minimized.json");
            } finally { ShowWindow(h, 9); }
            if (args[2] == "A") ScrollContrast(h, pid, args[1]);
            return 0;
        } catch (Exception e) { Console.Error.WriteLine(e); return 1; }
    }
}
