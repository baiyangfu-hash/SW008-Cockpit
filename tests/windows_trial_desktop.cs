using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Threading;
using System.Windows.Automation;

// External client for the shipped executable. All interaction goes to the native Qt window.
internal static class TrialDesktop
{
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr window);
    [DllImport("user32.dll")] static extern bool GetWindowRect(IntPtr window, out Rect rect);
    [DllImport("user32.dll")] static extern bool ScreenToClient(IntPtr window, ref Point location);
    [DllImport("user32.dll")] static extern bool PrintWindow(IntPtr window, IntPtr dc, uint flags);
    [DllImport("user32.dll")] static extern bool PostMessage(IntPtr window, uint message, IntPtr w, IntPtr l);
    [StructLayout(LayoutKind.Sequential)] struct Rect { public int Left, Top, Right, Bottom; }

    static AutomationElement[] Elements(AutomationElement root)
    {
        return root.FindAll(TreeScope.Descendants, Condition.TrueCondition).Cast<AutomationElement>().ToArray();
    }

    static AutomationElement Control(AutomationElement root, string id)
    {
        var children = Elements(root);
        var element = children.FirstOrDefault(e => e.Current.AutomationId == id ||
            e.Current.AutomationId.EndsWith("." + id, StringComparison.Ordinal));
        if (element != null) return element;
        if (id == "savePlanningDraft")
            return children.Single(e => e.Current.Name == "保存规划草稿");
        var combos = children.Where(e => e.Current.ControlType == ControlType.ComboBox)
            .OrderBy(e => e.Current.BoundingRectangle.Top).ToArray();
        if (id == "planningKind") return combos[1];
        double bottom = combos.Max(e => e.Current.BoundingRectangle.Bottom);
        var edits = children.Where(e => (e.Current.ControlType == ControlType.Edit ||
            e.Current.ControlType == ControlType.Document) && e.Current.BoundingRectangle.Top >= bottom)
            .OrderBy(e => e.Current.BoundingRectangle.Top).ToArray();
        return edits[id == "planningObjective" ? 0 : 1];
    }

    static void Post(IntPtr handle, uint message, int w, int l)
    {
        if (!PostMessage(handle, message, (IntPtr)w, (IntPtr)l)) throw new Exception("Posting window input failed");
    }

    static void Key(IntPtr handle, int key)
    {
        Post(handle, 0x100, key, 0); Post(handle, 0x101, key, 0);
        Thread.Sleep(150);
    }

    static void Click(IntPtr handle, AutomationElement element)
    {
        var r = element.Current.BoundingRectangle;
        if (r.IsEmpty || !element.Current.IsEnabled) throw new Exception("Control is unavailable: " + element.Current.Name);
        var pt = new Point((int)(r.X + r.Width / 2), (int)(r.Y + r.Height / 2));
        if (!ScreenToClient(handle, ref pt)) throw new Exception("Cannot translate the UIA coordinates");
        int xy = (pt.Y << 16) | (pt.X & 65535);
        Post(handle, 0x200, 0, xy); Post(handle, 0x201, 1, xy); Post(handle, 0x202, 0, xy);
        Thread.Sleep(180);
    }

    static void Type(IntPtr handle, AutomationElement field, string value)
    {
        object obj;
        if (field.TryGetCurrentPattern(ValuePattern.Pattern, out obj))
        {
            var editor = (ValuePattern)obj;
            if (!editor.Current.IsReadOnly)
            {
                try
                {
                    editor.SetValue(value);
                    if (editor.Current.Value == value) return;
                }
                catch (InvalidOperationException) {}
                catch (NotSupportedException) {}
            }
        }
        Click(handle, field);
        foreach (char c in value) Post(handle, 0x102, c, 1);
        Thread.Sleep(150);
    }

    static void Snapshot(IntPtr handle, string prefix)
    {
        Rect box;
        if (!GetWindowRect(handle, out box)) throw new Exception("Cannot measure native window");
        int width = box.Right - box.Left, height = box.Bottom - box.Top;
        using (var image = new Bitmap(width, height))
        using (var g = Graphics.FromImage(image))
        {
            IntPtr dc = g.GetHdc();
            bool ok;
            try { ok = PrintWindow(handle, dc, 2); }
            finally { g.ReleaseHdc(dc); }
            if (ok) image.Save(prefix + "-window.png", ImageFormat.Png);
            try
            {
                g.CopyFromScreen(box.Left, box.Top, 0, 0, image.Size);
                image.Save(prefix + "-screen.png", ImageFormat.Png);
            }
            catch (System.ComponentModel.Win32Exception) { if (!ok) throw; }
        }
    }

    [STAThread]
    static int Main(string[] args)
    {
        try
        {
            SetProcessDPIAware();
            IntPtr window = Process.GetProcessById(int.Parse(args[0])).MainWindowHandle;
            if (window == IntPtr.Zero) throw new Exception("Missing native GUI handle");
            var root = AutomationElement.FromHandle(window);
            SetForegroundWindow(window);
            if (args[1] == "save")
            {
                var deadline = DateTime.UtcNow.AddSeconds(12);
                while (Elements(root).All(e => e.Current.Name != "保存规划草稿") &&
                       DateTime.UtcNow < deadline) Thread.Sleep(150);
                var kind = Control(root, "planningKind");
                // The new form starts at index -1. Down selects its first, non-approving option.
                kind.SetFocus();
                Key(window, 0x28);
                var save = Control(root, "savePlanningDraft");
                while (!save.Current.IsEnabled && DateTime.UtcNow < deadline) Thread.Sleep(200);
                if (!save.Current.IsEnabled) throw new Exception("The form did not select the demo project and a draft kind");
                Type(window, Control(root, "planningObjective"), args[2]);
                Type(window, Control(root, "planningAcceptance"), "A uniquely named draft survives reopening");
                object invoke;
                if (save.TryGetCurrentPattern(InvokePattern.Pattern, out invoke)) ((InvokePattern)invoke).Invoke();
                else Click(window, save);
            }
            else if (args[1] == "capture")
            {
                Snapshot(window, args[2]);
                File.WriteAllLines(args[2] + "-accessibility.txt", Elements(root).Select(e =>
                    e.Current.ControlType.ProgrammaticName + " " + e.Current.AutomationId + " " + e.Current.Name));
            }
            else throw new Exception("Invalid desktop operation");
            return 0;
        }
        catch (Exception error) { Console.Error.WriteLine(error); return 1; }
    }
}
