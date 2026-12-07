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

    // Measure the painted scroll region in actual screen pixels. The empty left
    // gutter supplies a background reference on each scanline. Save each new
    // extremum so the measured boundaries can be recomputed from screenshots.
    static Rect Painted(IntPtr h, Rect window, Rect toolbar, string prefix, int step, Rect prior) {
        int x = (int)window.Left, y = (int)toolbar.Bottom;
        int w = (int)window.Width, height = (int)window.Bottom - y;
        using (var image = new System.Drawing.Bitmap(w, height, System.Drawing.Imaging.PixelFormat.Format32bppRgb)) {
            using (var graphics = System.Drawing.Graphics.FromImage(image))
                graphics.CopyFromScreen(x, y, 0, 0, image.Size);
            var rect = new System.Drawing.Rectangle(0, 0, w, height);
            var data = image.LockBits(rect, System.Drawing.Imaging.ImageLockMode.ReadOnly, image.PixelFormat);
            var pixels = new int[w * height];
            try {
                if (data.Stride != w * 4) throw new InvalidOperationException("Unexpected bitmap stride");
                Marshal.Copy(data.Scan0, pixels, 0, pixels.Length);
            } finally { image.UnlockBits(data); }
            int left = w, top = height, right = -1, bottom = -1;
            for (int iy = 0; iy < height; iy++) {
                int start = iy * w;
                for (int ix = 5; ix < w - 5; ix++) {
                    if (pixels[start + ix] == pixels[start + 3]) continue;
                    left = Math.Min(ix, left); right = Math.Max(ix, right);
                    top = Math.Min(iy, top); bottom = Math.Max(iy, bottom);
                }
            }
            if (right < left) return prior;
            var extent = Rect.Union(prior, new Rect(x + left, y + top, right - left + 1, bottom - top + 1));
            if (extent != prior) image.Save(prefix + "-edge-" + step + ".png");
            return extent;
        }
    }

    static AutomationElement DraftRow(AutomationElement root) {
        return root.FindAll(TreeScope.Descendants, new PropertyCondition(
            AutomationElement.ControlTypeProperty, ControlType.Text)).Cast<AutomationElement>()
            .Single(e => e.Current.AutomationId.EndsWith(".savedPlanningDraftRow", StringComparison.Ordinal));
    }

    static void ClipContrast(IntPtr h, int pid, string prefix) {
        if (!MoveWindow(h, 0, 0, 930, 630, true)) throw new InvalidOperationException("Resize failed");
        Thread.Sleep(350);
        var root = AutomationElement.FromHandle(h);
        var toolbar = root.FindFirst(TreeScope.Descendants, new PropertyCondition(
            AutomationElement.ControlTypeProperty, ControlType.ToolBar)).Current.BoundingRectangle;
        var window = root.Current.BoundingRectangle;
        var row = DraftRow(root);
        var first = row.Current.BoundingRectangle;
        double inset = first.Left - window.Left;
        var layout = new Rect(first.Left, toolbar.Bottom + inset, first.Width,
                              window.Bottom - inset - (toolbar.Bottom + inset));
        var painted = Rect.Empty;
        var trace = new List<object>();
        bool inside = false;
        for (int i = 0; i < 160; ++i) {
            var bounds = row.Current.BoundingRectangle;
            if (bounds.IsEmpty || root.Current.BoundingRectangle != window || GetForegroundWindow() != h)
                throw new InvalidOperationException("Cannot locate same foreground row/window");
            painted = Painted(h, window, toolbar, prefix, i, painted);
            trace.Add(new { step = i, row = Bounds(bounds), painted = Bounds(painted) });
            if (!inside && layout.Contains(bounds) && Hit(row, bounds, .25).exact && Hit(row, bounds, .75).exact) {
                Capture(h, pid, prefix + "-clip-in.json");
                TrialDesktop.Snapshot(h, prefix + "-clip-in");
                inside = true;
            }
            // The whole row overlaps the stationary toolbar area while remaining
            // inside the window. Require the measured pixels and both hits separately.
            if (inside && window.Contains(bounds) && bounds.Bottom <= toolbar.Bottom) break;
            if (bounds.Bottom < window.Top) break;
            int delta = bounds.Top > toolbar.Bottom + 70 ? -90 : -15;
            SendMessage(h, 0x020A, (IntPtr)(delta << 16), (IntPtr)((115 << 16) | 45));
            Thread.Sleep(300);
        }
        Capture(h, pid, prefix + "-clip-out.json");
        TrialDesktop.Snapshot(h, prefix + "-clip-out");
        var measurement = new { window = Bounds(window), toolbar = Bounds(toolbar),
            layout = Bounds(layout), painted = Bounds(painted), trace = trace };
        File.WriteAllText(prefix + "-viewport.json", new JavaScriptSerializer().Serialize(measurement));
    }

    static double[] Bounds(Rect r) {
        return r.IsEmpty ? null : new double[] { r.X, r.Y, r.Width, r.Height };
    }

    private sealed class PointHit {
        public double x, y;
        public bool exact;
        public List<object> chain = new List<object>();
    }

    static PointHit Hit(AutomationElement row, Rect r, double dy) {
        var pt = new Point(r.X + Math.Min(10, r.Width / 2), r.Y + dy * r.Height);
        var e = AutomationElement.FromPoint(pt);
        var result = new PointHit { x = pt.X, y = pt.Y, exact = e != null && Automation.Compare(row, e) };
        for (int depth = 0; e != null && depth < 64; depth++) {
            var info = e.Current;
            result.chain.Add(new { id = info.AutomationId, role = info.ControlType.ProgrammaticName,
                pid = info.ProcessId, hwnd = info.NativeWindowHandle });
            if (Automation.Compare(e, AutomationElement.FromHandle(observedWindow))) break;
            e = TreeWalker.RawViewWalker.GetParent(e);
        }
        return result;
    }

    static void Walk(AutomationElement parent, int index, int depth, List<object> rows) {
        if (depth > 128 || rows.Count > 5000) throw new InvalidOperationException("UIA tree budget exceeded");
        var walker = TreeWalker.RawViewWalker;
        for (var e = walker.GetFirstChild(parent); e != null; e = walker.GetNextSibling(e)) {
            var info = e.Current;
            Rect r = info.BoundingRectangle;
            bool candidate = info.AutomationId.EndsWith("savedPlanningDraftRow", StringComparison.Ordinal)
                || info.Name.Contains("REQ-COCKPIT-");
            var points = candidate && !r.IsEmpty && !IsIconic(observedWindow)
                && Screen.FromHandle(observedWindow).Bounds.Contains((int)r.Left + 10, (int)(r.Y + .75 * r.Height))
                && Screen.FromHandle(observedWindow).Bounds.Contains((int)r.Left + 10, (int)(r.Y + .25 * r.Height))
                ? new[] { Hit(e, r, .25), Hit(e, r, .75) } : new PointHit[0];
            bool hit = points.Length == 2 && points.All(p => p.exact);
            int i = rows.Count;
            rows.Add(new { parent = index, id = info.AutomationId, name = info.Name,
                role = info.ControlType.ProgrammaticName, pid = info.ProcessId, offscreen = info.IsOffscreen,
                invokable = e.GetSupportedPatterns().Contains(InvokePattern.Pattern),
                bounds = Bounds(r), hit = hit, points = points });
            Walk(e, i, depth + 1, rows);
        }
    }

    static IntPtr observedWindow;

    static void Capture(IntPtr h, int pid, string path) {
        var root = AutomationElement.FromHandle(h);
        observedWindow = h;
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
            if (args[2] == "B") ClipContrast(h, pid, args[1]);
            return 0;
        } catch (Exception e) { Console.Error.WriteLine(e); return 1; }
    }
}
