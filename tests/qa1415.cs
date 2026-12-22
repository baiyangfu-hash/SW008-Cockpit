// External observer only. Never load a Qt module or call an application method.
using System;
using System.IO;
using System.Linq;
using System.Management;
using System.Diagnostics;
using System.Threading;
using System.Runtime.InteropServices;
using System.Windows.Automation;
using System.Windows.Forms;
using E = System.Windows.Automation.AutomationElement;

internal static class Observe1415
{
    [DllImport("user32.dll")] static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern bool SetForegroundWindow(IntPtr window);
    [DllImport("user32.dll")] static extern uint GetClipboardSequenceNumber();
    [DllImport("user32.dll")] static extern IntPtr GetClipboardOwner();
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr w, out uint pid);
    [DllImport("user32.dll")] static extern void mouse_event(uint flags, uint x, uint y, uint data, UIntPtr extra);

    static int pid, phase = 10;
    static string a, b, folder;
    const string Title = "我的驾驶舱", Center = "工程中心", Shared = "Synthetic Rehearsal";

    static void Require(bool ok) { if (!ok) throw new InvalidOperationException(); }
    static void Wait(Func<bool> check, int ms)
    {
        var clock = Stopwatch.StartNew();
        do {
            if (check() && clock.ElapsedMilliseconds <= ms) return;
            Thread.Sleep(120);
        } while (clock.ElapsedMilliseconds < ms);
        throw new TimeoutException();
    }

    static E Window(string title)
    {
        IntPtr handle = GetForegroundWindow();
        uint owner;
        if (handle == IntPtr.Zero || GetWindowThreadProcessId(handle, out owner) == 0 || owner != pid) return null;
        var win = E.FromHandle(handle);
        return win.Current.Name == title && win.Current.IsEnabled ? win : null;
    }

    static E[] Items(E root)
    {
        Require(root.Current.ProcessId == pid);
        return root.FindAll(TreeScope.Descendants, Condition.TrueCondition).Cast<E>()
            .Where(e => e.Current.ProcessId == pid && !e.Current.IsOffscreen).ToArray();
    }

    static E Button(E root, string label)
    {
        return Items(root).Single(x => x.Current.Name == label && x.Current.ControlType == ControlType.Button);
    }

    static void Click(E win, E item)
    {
        var box = item.Current.BoundingRectangle;
        box.Intersect(win.Current.BoundingRectangle);
        Require(!box.IsEmpty && item.Current.ProcessId == pid && item.Current.IsEnabled && !item.Current.IsOffscreen);
        var pt = new System.Drawing.Point((int)(box.X + box.Width / 2), (int)(box.Y + box.Height / 2));
        Cursor.Position = pt;
        Thread.Sleep(100);
        var hit = E.FromPoint(new System.Windows.Point(pt.X, pt.Y));
        Require(hit != null && hit.Current.ProcessId == pid && Cursor.Position == pt);
        // An accessible label inside a button may own the actual hit.
        while (hit != null && !Automation.Compare(hit, item))
            hit = TreeWalker.RawViewWalker.GetParent(hit);
        Require(hit != null && GetForegroundWindow() == (IntPtr)win.Current.NativeWindowHandle && item.Current.IsEnabled);
        mouse_event(2, 0, 0, 0, UIntPtr.Zero);
        mouse_event(4, 0, 0, 0, UIntPtr.Zero);
    }

    static string Name(E x) { return x.Current.Name.Replace("\r", ""); }
    static bool Preview(E d)
    {
        var controls = Items(d);
        var row = controls.Single(x => x.Current.ControlType == ControlType.ListItem &&
            Name(x).Split('·').Last().Trim() == a);
        var labels = controls.Where(x => x.Current.ControlType == ControlType.Text).Select(Name).ToArray();
        var current = labels.Single(x => x.StartsWith("当前工程    "));
        var selected = labels.Single(x => x.StartsWith("已选 · "));
        var field = controls.Single(x => x.Current.ControlType == ControlType.Edit && Name(x) == "工程目录");
        return ((SelectionItemPattern)row.GetCurrentPattern(SelectionItemPattern.Pattern)).Current.IsSelected
            && ((ValuePattern)field.GetCurrentPattern(ValuePattern.Pattern)).Current.Value == folder
            && current.Contains(Shared) && current.EndsWith("    " + b) && !current.Contains(a)
            && selected.Contains(Shared) && selected.EndsWith("\n" + a) && !selected.Contains(b)
            && Button(d, "进入工程").Current.IsEnabled && Button(d, "复制 Agent 入门入口").Current.IsEnabled;
    }

    static void Copy()
    {
        phase = 21;
        var main = Window(Title);
        Click(main, Button(main, Center));
        phase = 22;
        Wait(() => Window(Center) != null, 12000);
        var d = Window(Center);
        // Fit the two registrations and A's control root on one page.
        Click(d, Button(d, "表格"));
        Wait(() => Items(d).Any(x => x.Current.ControlType == ControlType.ListItem &&
            Name(x).Split('·').Last().Trim() == a), 12000);
        var list = Items(d).Single(x => Name(x) == "已登记工程");
        var rows = Items(list).Where(x => x.Current.ControlType == ControlType.ListItem).ToArray();
        Require(rows.Single(x => Name(x).EndsWith(b)).Current.Name.Contains(Shared));
        var row = rows.Single(x => Name(x).Split('·').Last().Trim() == a);
        Require(Name(row).Contains(Shared));
        phase = 23;
        Click(d, row);
        Wait(() => Preview(d), 12000);
        File.WriteAllText("dialog", d.Current.NativeWindowHandle.ToString());
        phase = 24;
        var marker = Guid.NewGuid().ToString("N");
        Clipboard.SetText(marker);
        uint initial = GetClipboardSequenceNumber();
        string value = null;
        Click(d, Button(d, "复制 Agent 入门入口"));
        Wait(() => {
            value = Clipboard.GetText();
            return value != marker && value.Contains("--expect-identity") && GetClipboardSequenceNumber() != initial;
        }, 12000);
        phase = 25;
        uint owner;
        Require(GetWindowThreadProcessId(GetClipboardOwner(), out owner) != 0 && owner == pid);
        Require(Preview(d) && !value.Contains(b));
        File.WriteAllText("clip", value);
        Clipboard.Clear();
        Require(!Clipboard.ContainsText());
    }

    static void Enter()
    {
        phase = 31;
        var d = Window(Center);
        Require(d.Current.NativeWindowHandle.ToString() == File.ReadAllText("dialog") && Preview(d));
        Click(d, Button(d, "进入工程"));
        phase = 32;
        Wait(() => Window(Title) != null, 55000);
    }

    static string ReadReport(E element)
    {
        object pattern;
        if (element.TryGetCurrentPattern(ValuePattern.Pattern, out pattern))
            return ((ValuePattern)pattern).Current.Value;
        if (element.TryGetCurrentPattern(TextPattern.Pattern, out pattern))
            return ((TextPattern)pattern).DocumentRange.GetText(-1);
        throw new InvalidOperationException();
    }

    static void Wizard()
    {
        phase = 41;
        var main = Window(Title);
        string[] labels = null;
        Wait(() => {
            labels = Items(main).Where(x => x.Current.ControlType == ControlType.Text).Select(Name).ToArray();
            return labels.Contains(Shared + " · 业务编号 " + a)
                && labels.Any(x => x.StartsWith("下一步：")) && labels.Any(x => x.Contains("在办/待核对工单 1"));
        }, 45000);
        Require(!labels.Any(x => x.Contains(b)));
        File.WriteAllLines("wizard", labels);
        phase = 42;
        Click(main, Button(main, "查看只读体检报告"));
        phase = 43;
        string text = null;
        Wait(() => {
            var field = Items(main).SingleOrDefault(x => Name(x) == "驾驶舱入门体检报告");
            if (field == null) return false;
            text = ReadReport(field);
            return text != null && text.Contains("## §12");
        }, 45000);
        File.WriteAllText("gui", text);
        phase = 44;
        Click(main, Button(main, "关闭"));
        Wait(() => !Items(main).Any(x => Name(x) == "驾驶舱入门体检报告"), 12000);
    }

    // Phase 13 only. No output, focus changes or extra UIA walks inside the wait.
    delegate bool VisitWindow(IntPtr handle, IntPtr context);
    [DllImport("user32.dll")] static extern bool EnumWindows(VisitWindow visit, IntPtr context);
    [DllImport("user32.dll")] static extern bool IsWindowVisible(IntPtr handle);
    [DllImport("user32.dll", CharSet = CharSet.Unicode, ExactSpelling = true)]
    static extern int GetWindowTextW(IntPtr handle, System.Text.StringBuilder text, int size);

    sealed class CurrentB
    {
        // Seen bits survive foreground changes. 1 owner, 2 title, 4 enabled,
        // 8 enumeration complete, 16 fallback, 32 different registration, 64 required text.
        int seen, step, polls, ownerState, visible = -1;
        readonly Stopwatch elapsed = new Stopwatch();

        bool Sample()
        {
            polls++;
            step = 1;
            visible = -1;
            ownerState = 0;
            var handle = GetForegroundWindow();
            uint owner;
            if (handle == IntPtr.Zero) return false;
            ownerState = 1;
            if (GetWindowThreadProcessId(handle, out owner) == 0) return false;
            ownerState = 2;
            if (owner != pid) return false;
            ownerState = 3;
            seen |= 1;
            step = 2;
            var win = E.FromHandle(handle);
            step = 3;
            if (win.Current.Name != Title) return false;
            seen |= 2;
            step = 4;
            if (!win.Current.IsEnabled) return false;
            seen |= 4;
            // Preserve the original second foreground / PID / title / enabled check.
            step = 5;
            var current = Window(Title);
            Require(current != null);
            step = 6;
            var items = Items(current);
            visible = items.Length;
            seen |= 8;
            step = 7;
            foreach (var item in items) {
                string text = Name(item);
                if (text.Contains("登记编号 " + b)) {
                    seen |= 64;
                    return true;
                }
                if (text == "工程 " + b) seen |= 16;
                if (text.Contains("登记编号 LOCAL-")) seen |= 32;
            }
            return false;
        }

        // Terminal corroboration only. Native titles do not establish UIA or project identity.
        static int Census()
        {
            int flags = 0;
            bool complete = EnumWindows(delegate(IntPtr handle, IntPtr unused) {
                uint owner;
                if (GetWindowThreadProcessId(handle, out owner) == 0 || owner != pid) return true;
                flags |= 1;
                if (!IsWindowVisible(handle)) return true;
                flags |= 2;
                var title = new System.Text.StringBuilder(128);
                if (GetWindowTextW(handle, title, title.Capacity) > 0) {
                    if (title.ToString() == Title) flags |= 4;
                    if (title.ToString() == Center) flags |= 8;
                }
                return true;
            }, IntPtr.Zero);
            return complete ? flags : -1;
        }

        public void Observe()
        {
            bool probing = false;
            elapsed.Start();
            try {
                Wait(() => {
                    probing = true;
                    bool result = Sample();
                    probing = false; // Keep the final observation step on Wait timeout.
                    return result;
                }, 55000);
            } catch (Exception error) {
                elapsed.Stop();
                int reason = !probing && error is TimeoutException ? 1 :
                    error is ElementNotAvailableException ? 2 :
                    error is COMException ? 3 :
                    error is TimeoutException ? 4 :
                    step == 5 && error is InvalidOperationException ? 5 :
                    error is InvalidOperationException ? 6 : 9;
                int alive = -1, windows = -1;
                try {
                    using (var child = Process.GetProcessById(pid)) alive = child.HasExited ? 0 : 1;
                } catch (ArgumentException) { alive = 0; }
                catch (Exception) { alive = -1; }
                try { windows = Census(); } catch (Exception) { windows = -1; }
                try {
                    File.AppendAllText("events", String.Format(System.Globalization.CultureInfo.InvariantCulture,
                        "b_reason {0}\nb_step {1}\nb_polls {2}\nb_elapsed_ms {3}\nb_owner {4}\n" +
                        "b_seen {5}\nb_visible {6}\nb_windows {7}\nb_alive {8}\n",
                        reason, step, polls, elapsed.ElapsedMilliseconds, ownerState, seen, visible, windows, alive),
                        System.Text.Encoding.ASCII);
                } catch (Exception) { /* Missing telemetry remains unknown. Preserve the first failure. */ }
                throw;
            }
        }
    }

    static void SelectB(int launcher, string directory)
    {
        phase = 11;
        Wait(() => {
            using (var search = new ManagementObjectSearcher(
                "SELECT ProcessId, ExecutablePath FROM Win32_Process WHERE ParentProcessId=" + launcher + " AND Name='pythonw.exe'"))
            using (var rows = search.Get()) {
                var one = rows.Cast<ManagementObject>().SingleOrDefault();
                if (one == null) return false;
                Require(String.Equals((string)one["ExecutablePath"],
                    Path.GetFullPath(@"SW008-Cockpit-Trial\runtime\pythonw.exe"), StringComparison.OrdinalIgnoreCase));
                pid = Convert.ToInt32(one["ProcessId"]);
            }
            var child = Process.GetProcessById(pid);
            if (child.MainWindowTitle != Center) return false;
            SetForegroundWindow(child.MainWindowHandle);
            return Window(Center) != null;
        }, 55000);
        phase = 12;
        File.WriteAllText("pid", pid.ToString());
        var picker = new ProcessStartInfo(Path.GetFullPath("picker.exe"),
            pid + " enter-registered \"" + directory + "\" " + b);
        picker.UseShellExecute = false;
        picker.CreateNoWindow = true;
        using (var p = Process.Start(picker)) {
            Require(p.WaitForExit(45000));
            File.WriteAllText("picker-code", p.ExitCode.ToString());
            Require(p.ExitCode == 0);
        }
        phase = 13;
        new CurrentB().Observe();
    }

    [STAThread]
    static int Main(string[] arg)
    {
        try {
            SetProcessDPIAware();
            a = arg[1]; b = arg[2]; folder = arg[3];
            if (arg[0] == "current_b") SelectB(Int32.Parse(arg[4]), arg[5]);
            else {
                pid = Int32.Parse(File.ReadAllText("pid"));
                if (arg[0] == "preview_copy") Copy();
                else if (arg[0] == "enter_a") Enter();
                else if (arg[0] == "wizard") Wizard();
                else if (arg[0] == "close") {
                    phase = 51;
                    using (var p = Process.GetProcessById(pid)) {
                        Require(Window(Title) != null && p.CloseMainWindow() && p.WaitForExit(15000));
                        File.WriteAllText("gui-code", p.ExitCode.ToString());
                        Require(p.ExitCode == 0);
                    }
                } else return 99;
            }
            return 0;
        } catch (Exception) { return phase; }
    }
}
