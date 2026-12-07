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
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] static extern IntPtr FindWindow(string className, string title);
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

    static AutomationElement Named(AutomationElement root, string name)
    {
        var end = DateTime.UtcNow.AddSeconds(12);
        do
        {
            var control = Elements(root).FirstOrDefault(e => e.Current.Name == name);
            if (control != null) return control;
            Thread.Sleep(150);
        } while (DateTime.UtcNow < end);
        throw new Exception("Cannot find " + name);
    }

    static void Press(IntPtr handle, AutomationElement button)
    {
        object pattern;
        if (button.TryGetCurrentPattern(InvokePattern.Pattern, out pattern)) ((InvokePattern)pattern).Invoke();
        else Click(handle, button);
    }

    static AutomationElement Dialog(int processId, string title)
    {
        var rule = new AndCondition(new PropertyCondition(AutomationElement.ProcessIdProperty, processId),
            new PropertyCondition(AutomationElement.NameProperty, title));
        var end = DateTime.UtcNow.AddSeconds(12);
        do
        {
            var dialog = AutomationElement.RootElement.FindFirst(TreeScope.Children, rule);
            if (dialog != null) return dialog;
            // Owned modal windows can be nested beneath their parent in the UIA tree.
            var handle = FindWindow(null, title);
            if (handle != IntPtr.Zero)
            {
                dialog = AutomationElement.FromHandle(handle);
                if (dialog.Current.ProcessId == processId) return dialog;
            }
            Thread.Sleep(150);
        } while (DateTime.UtcNow < end);
        throw new Exception("No visible " + title + " for cockpit process " + processId);
    }

    static void EnterFolder(AutomationElement dialog, string folder)
    {
        var handle = (IntPtr)dialog.Current.NativeWindowHandle;
        var field = Elements(dialog).First(e => e.Current.ControlType == ControlType.Edit && e.Current.Name == "工程目录");
        Type(handle, field, folder);
        Press(handle, Named(dialog, "打开工程"));
    }

    internal static void Snapshot(IntPtr handle, string prefix)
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
            if (args[1] == "open-project")
            {
                EnterFolder(Dialog(int.Parse(args[0]), "选择工程"), args[2]);
            }
            else if (args[1] == "create-project")
            {
                // Post the click so UIA need not wait for the modal creation dialog to close.
                Click(window, Named(root, "新建 Python 工程…"));
                var dialog = Dialog(int.Parse(args[0]), "新建 Python 工程");
                var handle = (IntPtr)dialog.Current.NativeWindowHandle;
                var edits = Elements(dialog).Where(e => e.Current.ControlType == ControlType.Edit).ToArray();
                Type(handle, edits.Single(e => e.Current.Name == "工程名称"), args[3]);
                Type(handle, edits.Single(e => e.Current.Name == "存放目录"), args[2]);
                Click(handle, Named(dialog, "创建并打开"));
            }
            else if (args[1] == "invalid-project")
            {
                Press(window, Named(root, "切换工程"));
                var dialog = Dialog(int.Parse(args[0]), "选择工程");
                EnterFolder(dialog, args[2]);
                var end = DateTime.UtcNow.AddSeconds(12);
                while (!Elements(dialog).Any(e => e.Current.Name.Contains("打开失败")))
                {
                    if (DateTime.UtcNow >= end) throw new Exception("Missing failed-switch explanation");
                    Thread.Sleep(150);
                }
                Press((IntPtr)dialog.Current.NativeWindowHandle, Named(dialog, "取消"));
            }
            else if (args[1] == "save")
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
                if (!save.Current.IsEnabled) throw new Exception("The form did not select the external project and a draft kind");
                Type(window, Control(root, "planningObjective"), args[2]);
                Type(window, Control(root, "planningAcceptance"), "A uniquely named draft survives reopening");
                object invoke;
                if (save.TryGetCurrentPattern(InvokePattern.Pattern, out invoke)) ((InvokePattern)invoke).Invoke();
                else Click(window, save);
            }
            else if (args[1] == "seed-clip-queue")
            {
                for (int i = 0; i < 8; ++i)
                {
                    var title = "Viewport fixture item " + i;
                    // These plain clones have no declared stack. Supply the domain
                    // in the real form for each new item (the form resets on success).
                    var options = (TogglePattern)Control(root, "dailyOptions").GetCurrentPattern(TogglePattern.Pattern);
                    if (options.Current.ToggleState != ToggleState.On) options.Toggle();
                    Named(root, "技术域");
                    var domainField = Elements(root).Single(e => e.Current.AutomationId.EndsWith(".dailyDomain"));
                    Type(window, domainField, "SCPT");
                    Type(window, Control(root, "planningObjective"), title);
                    Press(window, Control(root, "submitDailyNote"));
                    var deadline = DateTime.UtcNow.AddSeconds(8);
                    while (!Elements(root).Any(e => e.Current.AutomationId.EndsWith(".dailyItemSummary")
                                                   && e.Current.Name.Contains(title)))
                    {
                        if (DateTime.UtcNow >= deadline) throw new Exception("Missing synthetic inbox item " + i);
                        Thread.Sleep(200);
                    }
                }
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
