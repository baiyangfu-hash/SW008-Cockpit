using System;
using System.Diagnostics;
using System.Drawing;
using System.Drawing.Imaging;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text.RegularExpressions;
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
    [DllImport("user32.dll")] static extern IntPtr WindowFromPoint(Point point);
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr window, out uint processId);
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
                    input = "value-pattern";
                    editor.SetValue(value);
                    if (editor.Current.Value == value) return;
                }
                catch (InvalidOperationException) {}
                catch (NotSupportedException) {}
            }
        }
        input = "posted-chars";
        Click(handle, field);
        foreach (char c in value) Post(handle, 0x102, c, 1);
        Thread.Sleep(150);
    }

    static AutomationElement Named(AutomationElement root, params string[] names)
    {
        return Named(root, null, names);
    }

    static AutomationElement Named(AutomationElement root, ControlType controlType, params string[] names)
    {
        var end = DateTime.UtcNow.AddSeconds(12);
        do
        {
            var control = Elements(root).FirstOrDefault(e => names.Contains(e.Current.Name) &&
                (controlType == null || e.Current.ControlType == controlType));
            if (control != null) return control;
            Thread.Sleep(150);
        } while (DateTime.UtcNow < end);
        throw new Exception("Cannot find " + string.Join(" or ", names));
    }

    static void Press(IntPtr handle, AutomationElement button)
    {
        object pattern;
        if (button.TryGetCurrentPattern(InvokePattern.Pattern, out pattern)) ((InvokePattern)pattern).Invoke();
        else Click(handle, button);
    }

    static string ValueMatches(AutomationElement element, string expected)
    {
        object pattern;
        if (!element.TryGetCurrentPattern(ValuePattern.Pattern, out pattern)) return "unavailable";
        return ((ValuePattern)pattern).Current.Value == expected ? "yes" : "no";
    }

    // SendInput uses a union sized for both mouse and keyboard events on x64.
    [StructLayout(LayoutKind.Sequential)] struct MouseInput {
        public int x, y;
        public uint data, flags, time;
        public UIntPtr extra;
    }
    [StructLayout(LayoutKind.Sequential)] struct KeyboardInput {
        public ushort key, scan;
        public uint flags, time;
        public UIntPtr extra;
    }
    [StructLayout(LayoutKind.Explicit)] struct InputData {
        [FieldOffset(0)] public MouseInput mouse;
        [FieldOffset(0)] public KeyboardInput keyboard;
    }
    [StructLayout(LayoutKind.Sequential)] struct Input { public uint type; public InputData data; }
    [StructLayout(LayoutKind.Sequential)] struct GuiThreadInfo {
        public uint size, flags;
        public IntPtr active, focus, capture, menu, move, caret;
        public Rect bounds;
    }
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern IntPtr GetAncestor(IntPtr hwnd, uint flag);
    [DllImport("user32.dll")] static extern bool GetGUIThreadInfo(uint thread, ref GuiThreadInfo info);
    [DllImport("user32.dll")] static extern int GetSystemMetrics(int index);
    [DllImport("user32.dll", SetLastError=true)] static extern uint SendInput(uint count, Input[] inputs, int size);

    static void SendDesktopInput(Input input)
    {
        if (SendInput(1, new[] { input }, Marshal.SizeOf(typeof(Input))) != 1)
            throw new Exception("Cannot send foreground input: " + Marshal.GetLastWin32Error());
    }

    static Point VisibleCenter(AutomationElement element)
    {
        var bounds = element.Current.BoundingRectangle;
        if (bounds.IsEmpty || element.Current.IsOffscreen || !element.Current.IsEnabled)
            throw new Exception("Picker control is unavailable: " + element.Current.Name);
        return new Point((int)(bounds.X + bounds.Width / 2), (int)(bounds.Y + bounds.Height / 2));
    }

    static void RequirePickerTarget(Point point, uint pid)
    {
        uint hitOwner, foregroundOwner;
        if (GetWindowThreadProcessId(WindowFromPoint(point), out hitOwner) == 0 || hitOwner != pid ||
            GetWindowThreadProcessId(GetForegroundWindow(), out foregroundOwner) == 0 || foregroundOwner != pid)
            throw new Exception("Picker is outside the foreground cockpit");
    }

    static void OpenPicker(AutomationElement stack, uint pid)
    {
        var point = VisibleCenter(stack);
        RequirePickerTarget(point, pid);
        // Absolute mouse coordinates use the full virtual desktop.
        var mouse = new Input();
        mouse.data.mouse.x = (int)Math.Round((point.X - GetSystemMetrics(76)) * 65535.0 / (GetSystemMetrics(78) - 1));
        mouse.data.mouse.y = (int)Math.Round((point.Y - GetSystemMetrics(77)) * 65535.0 / (GetSystemMetrics(79) - 1));
        mouse.data.mouse.flags = 0xC001; // MOVE | VIRTUALDESK | ABSOLUTE
        SendDesktopInput(mouse);
        Thread.Sleep(60);
        RequirePickerTarget(point, pid);
        mouse = new Input();
        mouse.data.mouse.flags = 2; // LEFTDOWN
        SendDesktopInput(mouse);
        mouse.data.mouse.flags = 4; // LEFTUP
        SendDesktopInput(mouse);
        Thread.Sleep(180);
    }

    static void PopupKey(ushort key, uint pid, IntPtr dialog, IntPtr popup)
    {
        uint owner;
        uint thread = GetWindowThreadProcessId(GetForegroundWindow(), out owner);
        var gui = new GuiThreadInfo();
        gui.size = (uint)Marshal.SizeOf(gui);
        if (owner != pid || !GetGUIThreadInfo(thread, ref gui) || gui.focus == IntPtr.Zero)
            throw new Exception("No native keyboard focus in the cockpit");
        var focusRoot = GetAncestor(gui.focus, 2); // GA_ROOT
        if (focusRoot != dialog && focusRoot != popup) throw new Exception("Focus left the picker");

        var input = new Input();
        input.type = 1; // INPUT_KEYBOARD
        input.data.keyboard.key = key;
        if (key == 0x24 || key == 0x28) input.data.keyboard.flags = 1; // Extended navigation key
        SendDesktopInput(input);
        input.data.keyboard.flags |= 2; // KEYUP
        SendDesktopInput(input);
    }

    static bool VisibleSelection(AutomationElement stack, string expected)
    {
        var selected = Elements(stack).Where(item => item.Current.ControlType == ControlType.ListItem &&
            !item.Current.IsOffscreen && !item.Current.BoundingRectangle.IsEmpty &&
            ((SelectionItemPattern)item.GetCurrentPattern(SelectionItemPattern.Pattern)).Current.IsSelected)
            .Select(item => item.Current.Name).ToArray();
        return selected.Length == 1 && selected[0] == expected;
    }

    static void WaitForPicker(Func<bool> condition, string failure)
    {
        var deadline = DateTime.UtcNow.AddSeconds(12);
        while (!condition())
        {
            if (DateTime.UtcNow >= deadline) throw new Exception(failure);
            Thread.Sleep(40);
        }
    }

    static void ChoosePython(IntPtr dialog, AutomationElement stack, bool cancel)
    {
        uint pid = (uint)stack.Current.ProcessId;
        OpenPicker(stack, pid);
        var list = (ExpandCollapsePattern)stack.GetCurrentPattern(ExpandCollapsePattern.Pattern);
        WaitForPicker(() => list.Current.ExpandCollapseState == ExpandCollapseState.Expanded, "List did not open");
        var point = VisibleCenter(Named(stack, ControlType.ListItem, "Python"));
        var popup = WindowFromPoint(point);
        uint owner;
        if (GetWindowThreadProcessId(popup, out owner) == 0 || owner != pid) throw new Exception("Unexpected popup owner");

        PopupKey(0x24, pid, dialog, popup); // Home
        WaitForPicker(() => VisibleSelection(stack, "选择工程类型…"), "Home did not highlight the placeholder");
        PopupKey(0x28, pid, dialog, popup); // Down highlights without committing
        WaitForPicker(() => VisibleSelection(stack, "Python"), "Down did not highlight Python");
        PopupKey(cancel ? (ushort)0x1b : (ushort)0x0d, pid, dialog, popup);
        WaitForPicker(() => list.Current.ExpandCollapseState == ExpandCollapseState.Collapsed, "List did not close");
        Console.Error.WriteLine("Picker closed after {0}; Python value match={1}",
            cancel ? "Esc" : "Enter", ValueMatches(stack, "Python"));
    }

    static string CreateStatus(AutomationElement dialog, string name, string directory)
    {
        var labels = Elements(dialog).Where(item => item.Current.ControlType == ControlType.Text)
            .Select(item => item.Current.Name).ToArray();
        if (labels.Any(label => label.Contains("请选择工程类型"))) return "missing-type";
        if (labels.Any(label => label.Contains("请输入工程名称并选择已存在的存放目录"))) return "invalid-name-or-directory";
        if (labels.Any(label => label.Contains("可用模板（需要"))) return "missing-template";
        if (labels.Any(label => label.Contains("PLC 新建要求"))) return "plc-spec-required";
        var prefix = Regex.Escape("模板 python-starter\n创建位置 " + Path.Combine(directory, "SW-"));
        var preview = "^" + prefix + @"[0-9]{4}-[0-9]{3,}_" + Regex.Escape(name) + "$";
        if (labels.Any(label => Regex.IsMatch(label.Replace("\r\n", "\n"), preview, RegexOptions.IgnoreCase)))
            return "python-target-confirmed";
        if (labels.Any(label => label.Contains("创建位置"))) return "wrong-preview";
        return "unavailable";
    }

    static void ReportCreateState(AutomationElement dialog, AutomationElement stack, AutomationElement name,
        AutomationElement directory, AutomationElement create, string expectedName, string expectedDirectory)
    {
        try
        {
            Console.Error.WriteLine("Create form: enabled={0}; boundsEmpty={1}; pythonValueMatches={2}; nameMatches={3}; directoryMatches={4}; status={5}; processAlive={6}",
                create.Current.IsEnabled, create.Current.BoundingRectangle.IsEmpty,
                stack == null ? "unavailable" : ValueMatches(stack, "Python"),
                ValueMatches(name, expectedName), ValueMatches(directory, expectedDirectory), CreateStatus(dialog, expectedName, expectedDirectory),
                !Process.GetProcessById(dialog.Current.ProcessId).HasExited);
        }
        catch (Exception error) { Console.Error.WriteLine("Could not inspect the create form: " + error.GetType().Name); }
    }

    static AutomationElement Dialog(int processId, params string[] titles)
    {
        var titleRules = titles.Select(title => (Condition)new PropertyCondition(AutomationElement.NameProperty, title)).ToArray();
        var rule = new AndCondition(new PropertyCondition(AutomationElement.ProcessIdProperty, processId),
            titleRules.Length == 1 ? titleRules[0] : new OrCondition(titleRules));
        var end = DateTime.UtcNow.AddSeconds(12);
        do
        {
            var dialog = AutomationElement.RootElement.FindFirst(TreeScope.Children, rule);
            if (dialog != null) return dialog;
            // Owned modal windows can be nested beneath their parent in the UIA tree.
            foreach (var title in titles)
            {
                var handle = FindWindow(null, title);
                if (handle == IntPtr.Zero) continue;
                dialog = AutomationElement.FromHandle(handle);
                if (dialog.Current.ProcessId == processId) return dialog;
            }
            Thread.Sleep(150);
        } while (DateTime.UtcNow < end);
        throw new Exception("No visible " + string.Join(" or ", titles) + " for cockpit process " + processId);
    }

    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr window);
    [DllImport("user32.dll")] static extern bool IsWindowEnabled(IntPtr window);
    static string input = "none", stage = "start";

    static void Trace(int pid)
    {
        string kind = "other";
        foreach (var title in new[] { "选择工程目录", "确认打开已有工程", "只读体检报告", "工程中心", "我的驾驶舱" })
        {
            var hwnd = FindWindow(null, title);
            uint owner;
            if (hwnd != IntPtr.Zero && IsWindowVisible(hwnd) &&
                GetWindowThreadProcessId(hwnd, out owner) != 0 && owner == (uint)pid)
            {
                kind = title;
                break;
            }
        }
        bool alive;
        try { using (var process = Process.GetProcessById(pid)) alive = !process.HasExited; }
        catch (ArgumentException) { alive = false; }
        Console.Error.WriteLine("Desktop stage={0} input={1} window={2} alive={3}", stage, input, kind, alive);
    }

    static AutomationElement Owned(int pid, string title)
    {
        stage = title;
        var dialog = Dialog(pid, title);
        var hwnd = (IntPtr)dialog.Current.NativeWindowHandle;
        uint owner;
        if (dialog.Current.ProcessId != pid || dialog.Current.Name != title || !IsWindowVisible(hwnd) ||
            !IsWindowEnabled(hwnd) || GetWindowThreadProcessId(hwnd, out owner) == 0 || owner != (uint)pid)
            throw new Exception("Unexpected desktop window");
        return dialog;
    }

    static void ClickOwned(AutomationElement dialog, AutomationElement control)
    {
        if (control.Current.ProcessId != dialog.Current.ProcessId || control.Current.IsOffscreen ||
            !control.Current.IsEnabled) throw new Exception("Unexpected desktop control");
        Click((IntPtr)dialog.Current.NativeWindowHandle, control);
    }

    static void SelectClone(int pid, string folder, string registeredId)
    {
        var dialog = Owned(pid, "工程中心");
        var field = Named(dialog, ControlType.Edit, "工程目录");
        var enter = Named(dialog, ControlType.Button, "进入工程");
        if (registeredId != null)
        {
            stage = "registered-row";
            input = "list-click";
            var list = Named(dialog, "已登记工程");
            var row = Elements(list).Single(e => e.Current.ControlType == ControlType.ListItem &&
                !e.Current.IsOffscreen && e.Current.Name.Split('·').Last().Trim() == registeredId);
            ClickOwned(dialog, row);
            stage = "registered-identity";
            if (ValueMatches(field, folder) != "yes" || !enter.Current.IsEnabled)
                throw new Exception("Registered directory or state mismatch");
            Trace(pid);
            ClickOwned(dialog, enter);
            return;
        }

        stage = "new-directory";
        if (ValueMatches(field, "") != "yes") throw new Exception("Expected a clean profile");
        input = "posted-chars";
        ClickOwned(dialog, field);
        var handle = (IntPtr)dialog.Current.NativeWindowHandle;
        foreach (char c in folder) Post(handle, 0x102, c, 1);
        var end = DateTime.UtcNow.AddSeconds(12);
        while (ValueMatches(field, folder) != "yes" && DateTime.UtcNow < end) Thread.Sleep(100);
        if (ValueMatches(field, folder) != "yes" || enter.Current.IsEnabled)
            throw new Exception("New directory or state mismatch");
        ClickOwned(dialog, Named(dialog, ControlType.Button, "打开已有工程／接管…", "接管本地目录…"));
        var preview = Owned(pid, "确认打开已有工程");
        if (!Elements(preview).Any(e => e.Current.ControlType == ControlType.Text &&
            e.Current.Name.Replace("\r", "").Split('\n').Contains(folder)))
            throw new Exception("Unexpected preview directory");
        var yes = Elements(preview).Single(e => e.Current.ControlType == ControlType.Button &&
            (e.Current.Name == "Yes" || e.Current.Name == "是"));
        Trace(pid);
        ClickOwned(preview, yes);
        Owned(pid, "只读体检报告");
    }

    static void VerifyReport(int pid, string projectId)
    {
        var report = Owned(pid, "只读体检报告");
        var body = Named(report, "驾驶舱入门体检报告");
        input = "read-only";
        stage = "read-only-report";
        if (body.Current.ProcessId != pid || body.Current.IsOffscreen) throw new Exception("Report not visible");
        object pattern;
        string text;
        if (body.TryGetCurrentPattern(ValuePattern.Pattern, out pattern))
        {
            var value = ((ValuePattern)pattern).Current;
            if (!value.IsReadOnly) throw new Exception("Editable report");
            text = value.Value;
        }
        else
        {
            var range = ((TextPattern)body.GetCurrentPattern(TextPattern.Pattern)).DocumentRange;
            if (!Object.Equals(range.GetAttributeValue(TextPattern.IsReadOnlyAttribute), true))
                throw new Exception("Cannot establish read-only report");
            text = range.GetText(-1);
        }
        if (!text.Contains("项目 `" + projectId + "`") ||
            Regex.Matches(text, @"## §\d+ ").Count != 13 || Regex.Matches(text, "下一步：").Count != 1)
            throw new Exception("Unexpected report identity or coverage");
        Trace(pid);
        ClickOwned(report, Named(report, ControlType.Button, "关闭"));
    }

    static void EnterFolder(AutomationElement dialog, string folder, bool confirm)
    {
        var handle = (IntPtr)dialog.Current.NativeWindowHandle;
        var field = Elements(dialog).First(e => e.Current.ControlType == ControlType.Edit && e.Current.Name == "工程目录");
        Type(handle, field, folder);
        if (!confirm && ValueMatches(field, folder) != "yes") throw new Exception("Missing invalid path");
        var open = Named(dialog, "打开工程", "打开已有工程／接管…");
        var previews = open.Current.Name != "打开工程";
        Click(handle, open);
        if (previews && confirm)
        {
            var preview = Dialog(dialog.Current.ProcessId, "确认打开已有工程");
            Click((IntPtr)preview.Current.NativeWindowHandle, Named(preview, "Yes", "是"));
        }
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
            if (args[1] == "enter-registered" || args[1] == "first-takeover")
            {
                SelectClone(int.Parse(args[0]), args[2], args[1] == "enter-registered" ? args[3] : null);
            }
            else if (args[1] == "verify-report")
            {
                VerifyReport(int.Parse(args[0]), args[2]);
            }
            else if (args[1] == "open-project")
            {
                EnterFolder(Dialog(int.Parse(args[0]), "工程中心", "选择工程"), args[2], true);
            }
            else if (args[1] == "create-project")
            {
                // Post the click so UIA need not wait for the modal creation dialog to close.
                Click(window, Named(root, "新建工程…", "新建 Python 工程…"));
                var dialog = Dialog(int.Parse(args[0]), "新建工程", "新建 Python 工程");
                var handle = (IntPtr)dialog.Current.NativeWindowHandle;
                AutomationElement stack = null;
                if (dialog.Current.Name == "新建工程")
                {
                    stack = Named(dialog, ControlType.ComboBox, "工程类型");
                }
                var edits = Elements(dialog).Where(e => e.Current.ControlType == ControlType.Edit).ToArray();
                var name = edits.Single(e => e.Current.Name == "工程名称");
                var directory = edits.Single(e => e.Current.Name == "存放目录");
                Type(handle, name, args[3]);
                Type(handle, directory, args[2]);
                var create = Named(dialog, ControlType.Button, "创建并打开");
                if (stack != null)
                {
                    ReportCreateState(dialog, stack, name, directory, create, args[3], args[2]);
                    if (create.Current.IsEnabled || CreateStatus(dialog, args[3], args[2]) != "missing-type")
                        throw new Exception("The untyped project form did not reject creation");
                    ChoosePython(handle, stack, true);
                    ReportCreateState(dialog, stack, name, directory, create, args[3], args[2]);
                    if (create.Current.IsEnabled || ValueMatches(stack, "选择工程类型…") != "yes" ||
                        CreateStatus(dialog, args[3], args[2]) != "missing-type")
                        throw new Exception("Esc did not preserve the untyped form");

                    ChoosePython(handle, stack, false);
                    WaitForPicker(() => create.Current.IsEnabled && CreateStatus(dialog, args[3], args[2]) == "python-target-confirmed",
                        "Python starter preview and create button did not become ready");
                    ReportCreateState(dialog, stack, name, directory, create, args[3], args[2]);
                    if (ValueMatches(stack, "Python") != "yes" || ValueMatches(name, args[3]) != "yes" ||
                        ValueMatches(directory, args[2]) != "yes")
                        throw new Exception("The Python create form was not ready to submit");
                }
                Click(handle, create);
            }
            else if (args[1] == "invalid-project")
            {
                Click(window, Named(root, "工程中心", "切换工程"));
                var dialog = Dialog(int.Parse(args[0]), "工程中心", "选择工程");
                stage = "invalid-directory";
                EnterFolder(dialog, args[2], false);
                var end = DateTime.UtcNow.AddSeconds(12);
                while (!Elements(dialog).Any(e => e.Current.Name.Contains("打开失败")))
                {
                    if (DateTime.UtcNow >= end) throw new Exception("Missing failed-switch explanation");
                    Thread.Sleep(150);
                }
                Trace(int.Parse(args[0]));
                Press((IntPtr)dialog.Current.NativeWindowHandle, Named(dialog, "取消"));
            }
            else if (args[1] == "copy-onboard")
            {
                Click(window, Named(root, "工程中心"));
                var dialog = Dialog(int.Parse(args[0]), "工程中心");
                var handle = (IntPtr)dialog.Current.NativeWindowHandle;
                string marker = Guid.NewGuid().ToString();
                System.Windows.Forms.Clipboard.SetText(marker);
                Press(handle, Named(dialog, ControlType.Button, "复制 Agent 入门入口"));
                var end = DateTime.UtcNow.AddSeconds(12);
                do
                {
                    var value = System.Windows.Forms.Clipboard.GetText();
                    if (value.Contains("--expect-identity") && value != marker)
                    {
                        File.WriteAllText(args[2], value);
                        Press(handle, Named(dialog, "取消"));
                        return 0;
                    }
                    Thread.Sleep(150);
                } while (DateTime.UtcNow < end);
                throw new Exception("No Agent onboard handoff on the native clipboard");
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
            else if (args[1] == "capture-create")
            {
                // MainWindowHandle can still be the project center behind the modal.
                var modal = FindWindow(null, "新建工程");
                uint owner;
                if (modal != IntPtr.Zero && GetWindowThreadProcessId(modal, out owner) != 0 && owner == (uint)int.Parse(args[0]))
                {
                    window = modal;
                    root = AutomationElement.FromHandle(window);
                }
                Snapshot(window, args[2]);
                File.WriteAllLines(args[2] + "-accessibility.txt", Elements(root).Select(item =>
                {
                    var detail = item.Current.ControlType.ProgrammaticName + " " + item.Current.Name;
                    object pattern;
                    if (item.TryGetCurrentPattern(ValuePattern.Pattern, out pattern))
                        detail += " value=" + ((ValuePattern)pattern).Current.Value;
                    if (item.TryGetCurrentPattern(SelectionItemPattern.Pattern, out pattern))
                        detail += " selected=" + ((SelectionItemPattern)pattern).Current.IsSelected;
                    return detail;
                }));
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
        catch (Exception error)
        {
            if (args.Length > 1 && (args[1] == "enter-registered" || args[1] == "first-takeover" ||
                args[1] == "verify-report" || args[1] == "invalid-project"))
            {
                Trace(int.Parse(args[0]));
                Console.Error.WriteLine("Desktop failure: " + error.GetType().Name);
            }
            else Console.Error.WriteLine(error);
            return 1;
        }
    }
}
