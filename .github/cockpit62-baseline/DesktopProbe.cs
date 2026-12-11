// Adapted from SW008-Cockpit tests/windows_trial_desktop.cs (Apache-2.0).
// Source revisions are identified in the accompanying checklist.
using System;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Automation;

internal static class DesktopProbe
{
    [StructLayout(LayoutKind.Sequential)]
    private struct Point
    {
        public int X;
        public int Y;
    }

    [DllImport("user32.dll")] private static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] private static extern bool ScreenToClient(IntPtr handle, ref Point point);
    [DllImport("user32.dll")] private static extern bool PostMessage(IntPtr handle, uint message, IntPtr w, IntPtr l);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern IntPtr FindWindow(string className, string title);

    [DllImport("user32.dll")] private static extern bool OpenClipboard(IntPtr window);
    [DllImport("user32.dll")] private static extern bool CloseClipboard();
    [DllImport("user32.dll", SetLastError = true)] private static extern int CountClipboardFormats();
    [DllImport("user32.dll")] private static extern uint GetClipboardSequenceNumber();
    [DllImport("user32.dll")] private static extern IntPtr GetClipboardOwner();
    [DllImport("user32.dll")] private static extern IntPtr GetClipboardData(uint format);
    [DllImport("user32.dll")] private static extern bool EmptyClipboard();
    [DllImport("user32.dll")] private static extern uint GetWindowThreadProcessId(IntPtr window, out uint process);
    [DllImport("kernel32.dll")] private static extern IntPtr GlobalLock(IntPtr memory);
    [DllImport("kernel32.dll")] private static extern bool GlobalUnlock(IntPtr memory);
    [DllImport("kernel32.dll")] private static extern void SetLastError(uint error);
    [DllImport("user32.dll")] private static extern IntPtr OpenInputDesktop(uint flags, bool inherit, uint access);
    [DllImport("user32.dll")] private static extern bool CloseDesktop(IntPtr desktop);
    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern bool GetUserObjectInformation(
        IntPtr handle, int index, StringBuilder value, int capacity, out uint needed);
    [DllImport("wtsapi32.dll", CharSet = CharSet.Unicode)]
    private static extern bool WTSQuerySessionInformation(
        IntPtr server, int session, int infoClass, out IntPtr data, out uint length);
    [DllImport("wtsapi32.dll")] private static extern void WTSFreeMemory(IntPtr data);

    private sealed class NativeCheckFailed : Exception
    {
        public readonly int ExitCode;

        public NativeCheckFailed(int exitCode, string message) : base(message)
        {
            ExitCode = exitCode;
        }
    }

    private static void RequireUnlockedDesktop()
    {
        IntPtr state;
        uint length;
        int session = Process.GetCurrentProcess().SessionId;
        // WTSConnectState (8) must be WTSActive (0).
        if (!WTSQuerySessionInformation(IntPtr.Zero, session, 8, out state, out length))
            throw new NativeCheckFailed(13, "Interactive desktop state is unavailable");
        try
        {
            if (state == IntPtr.Zero || length < 4 || Marshal.ReadInt32(state) != 0)
                throw new NativeCheckFailed(13, "An active interactive Windows session is required");
        }
        finally { if (state != IntPtr.Zero) WTSFreeMemory(state); }

        // UOI_NAME (2) on a desktop opened with DESKTOP_READOBJECTS (1).
        var desktop = OpenInputDesktop(0, false, 1);
        if (desktop == IntPtr.Zero)
            throw new NativeCheckFailed(13, "Input desktop is inaccessible");
        try
        {
            var name = new StringBuilder(128);
            uint needed;
            if (!GetUserObjectInformation(desktop, 2, name, name.Capacity * 2, out needed) ||
                !String.Equals(name.ToString(), "Default", StringComparison.OrdinalIgnoreCase) ||
                AutomationElement.RootElement == null)
                throw new NativeCheckFailed(13, "An unlocked default desktop with UI Automation is required");
        }
        finally { CloseDesktop(desktop); }
    }

    private static int FormatCount()
    {
        SetLastError(0);
        var count = CountClipboardFormats();
        if (count == 0 && Marshal.GetLastWin32Error() != 0)
            throw new NativeCheckFailed(13, "Clipboard format count is unavailable");
        return count;
    }

    private static uint RequireEmptyClipboard()
    {
        if (!OpenClipboard(IntPtr.Zero))
            throw new NativeCheckFailed(13, "The clipboard cannot be locked for preflight");
        try
        {
            if (FormatCount() != 0)
                throw new NativeCheckFailed(10, "The clipboard is not empty");
            return GetClipboardSequenceNumber();
        }
        finally { CloseClipboard(); }
    }

    private static string ReadAndCleanOwnedHandoff(int processId, uint before)
    {
        if (!OpenClipboard(IntPtr.Zero))
            return null;
        try
        {
            if (FormatCount() == 0)
                return null;
            uint ownerProcess;
            var owner = GetClipboardOwner();
            if (owner == IntPtr.Zero || GetWindowThreadProcessId(owner, out ownerProcess) == 0 ||
                ownerProcess != (uint)processId)
                throw new NativeCheckFailed(11, "Clipboard content is not owned by the verified cockpit process");
            var memory = GetClipboardData(13); // CF_UNICODETEXT
            var pointer = memory == IntPtr.Zero ? IntPtr.Zero : GlobalLock(memory);
            if (pointer == IntPtr.Zero)
                throw new NativeCheckFailed(11, "The cockpit did not provide Unicode handoff text");
            string value;
            try { value = Marshal.PtrToStringUni(pointer); }
            finally { GlobalUnlock(memory); }
            if (String.IsNullOrEmpty(value) ||
                !value.StartsWith("请接入我在驾驶舱中已选定的项目 ", StringComparison.Ordinal) ||
                !value.Contains("--expect-identity") ||
                GetClipboardOwner() != owner || GetClipboardSequenceNumber() == before)
                throw new NativeCheckFailed(11, "The cockpit data could not be identified as this handoff");
            if (!EmptyClipboard() || FormatCount() != 0)
                throw new NativeCheckFailed(12, "Could not verify cleanup of the owned handoff");
            return value;
        }
        finally { CloseClipboard(); }
    }

    private static AutomationElement WaitFor(Func<AutomationElement> find, string failure)
    {
        var timer = Stopwatch.StartNew();
        do
        {
            var found = find();
            if (found != null)
                return found;
            Thread.Sleep(150);
        } while (timer.Elapsed.TotalSeconds < 12);
        throw new InvalidOperationException(failure);
    }

    private static AutomationElement Center(int processId)
    {
        const string title = "工程中心";
        var rule = new AndCondition(
            new PropertyCondition(AutomationElement.ProcessIdProperty, processId),
            new PropertyCondition(AutomationElement.NameProperty, title));
        return WaitFor(() =>
        {
            var direct = AutomationElement.RootElement.FindFirst(TreeScope.Children, rule);
            if (direct != null)
                return direct;
            var handle = FindWindow(null, title);
            if (handle == IntPtr.Zero)
                return null;
            var modal = AutomationElement.FromHandle(handle);
            return modal.Current.ProcessId == processId ? modal : null;
        }, "Native project center was not found in the packaged process");
    }

    private static AutomationElement Control(AutomationElement root, string name, ControlType type)
    {
        var nameTest = new PropertyCondition(AutomationElement.NameProperty, name);
        Condition rule = type == null ? nameTest : (Condition)new AndCondition(
            nameTest, new PropertyCondition(AutomationElement.ControlTypeProperty, type));
        return WaitFor(() => root.FindAll(TreeScope.Descendants, rule)
            .Cast<AutomationElement>().FirstOrDefault(item =>
                item.Current.IsEnabled && !item.Current.IsOffscreen),
            "Required enabled native control was not found: " + name);
    }

    private static IntPtr Handle(AutomationElement element)
    {
        var handle = (IntPtr)element.Current.NativeWindowHandle;
        if (handle == IntPtr.Zero)
            throw new InvalidOperationException("Native window handle is unavailable");
        return handle;
    }

    private static void Post(IntPtr handle, uint message, int w, int l)
    {
        if (!PostMessage(handle, message, (IntPtr)w, (IntPtr)l))
            throw new InvalidOperationException("Posting native window input failed");
    }

    private static void Click(IntPtr handle, AutomationElement control)
    {
        var rectangle = control.Current.BoundingRectangle;
        if (rectangle.IsEmpty || !control.Current.IsEnabled || control.Current.IsOffscreen)
            throw new InvalidOperationException("Native control is unavailable");
        var point = new Point {
            X = (int)(rectangle.X + rectangle.Width / 2),
            Y = (int)(rectangle.Y + rectangle.Height / 2)
        };
        if (!ScreenToClient(handle, ref point))
            throw new InvalidOperationException("Could not translate native control coordinates");
        var position = (point.Y << 16) | (point.X & 65535);
        Post(handle, 0x200, 0, position);
        Post(handle, 0x201, 1, position);
        Post(handle, 0x202, 0, position);
    }

    private static void Press(IntPtr handle, AutomationElement control)
    {
        object pattern;
        if (control.TryGetCurrentPattern(InvokePattern.Pattern, out pattern))
            ((InvokePattern)pattern).Invoke();
        else
            Click(handle, control);
    }

    private static void SwitchRegistered(int processId, string project)
    {
        var center = Center(processId);
        var window = Handle(center);
        var field = Control(center, "工程目录", ControlType.Edit);
        object pattern;
        if (field.TryGetCurrentPattern(ValuePattern.Pattern, out pattern))
        {
            var editor = (ValuePattern)pattern;
            if (!editor.Current.IsReadOnly)
            {
                try { editor.SetValue(project); }
                catch (InvalidOperationException) { }
                catch (NotSupportedException) { }
                if (editor.Current.Value == project)
                {
                    Click(window, Control(center, "切换到所选工程", ControlType.Button));
                    return;
                }
            }
        }
        // The startup field is empty under the disposable profile. Preserve the
        // existing v1.3.5 desktop driver's keyboard fallback for Qt controls.
        Click(window, field);
        foreach (var character in project)
            Post(window, 0x102, character, 1);
        Click(window, Control(center, "切换到所选工程", ControlType.Button));
    }

    private static void CopyOnboard(int processId, string destination)
    {
        RequireUnlockedDesktop();
        RequireEmptyClipboard();
        var main = Process.GetProcessById(processId).MainWindowHandle;
        if (main == IntPtr.Zero)
            throw new InvalidOperationException("Cockpit main window is missing");
        Click(main, Control(AutomationElement.FromHandle(main), "工程中心", null));
        var center = Center(processId);
        var control = Control(center, "复制 Agent 入门入口", ControlType.Button);
        var before = RequireEmptyClipboard();
        Click(Handle(center), control);
        var timer = Stopwatch.StartNew();
        do
        {
            var value = ReadAndCleanOwnedHandoff(processId, before);
            if (value != null)
            {
                Console.WriteLine("clipboard_cleared_and_empty");
                File.WriteAllText(destination, value);
                Press(Handle(center), Control(center, "取消", ControlType.Button));
                return;
            }
            Thread.Sleep(150);
        } while (timer.Elapsed.TotalSeconds < 12);
        throw new NativeCheckFailed(11, "The clipboard did not receive a verified onboard command");
    }

    [STAThread]
    private static int Main(string[] args)
    {
        try
        {
            SetProcessDPIAware();
            if (!Environment.Is64BitProcess || Thread.CurrentThread.GetApartmentState() != ApartmentState.STA)
                throw new NativeCheckFailed(13, "A 64-bit Win32 STA driver is required");
            if (args.Length == 1 && args[0] == "preflight")
            {
                RequireUnlockedDesktop();
                RequireEmptyClipboard();
                return 0;
            }
            if (args.Length != 3)
                throw new ArgumentException("Expected GUI PID, phase and project path or clipboard file");
            int pid = int.Parse(args[0]);
            switch (args[1])
            {
                case "switch":
                    SwitchRegistered(pid, args[2]);
                    break;
                case "copy-onboard":
                    CopyOnboard(pid, args[2]);
                    break;
                default:
                    throw new ArgumentException("Unknown desktop probe phase");
            }
            return 0;
        }
        catch (NativeCheckFailed error)
        {
            Console.Error.WriteLine(error.Message);
            return error.ExitCode;
        }
        catch (Exception)
        {
            Console.Error.WriteLine("Native desktop action failed");
            return 1;
        }
    }
}
