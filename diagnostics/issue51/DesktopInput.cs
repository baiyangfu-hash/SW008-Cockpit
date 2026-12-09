using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

internal static class DesktopInput
{
    [StructLayout(LayoutKind.Sequential)] internal struct Rect { public int left, top, right, bottom; }
    [StructLayout(LayoutKind.Sequential)] internal struct Mouse { public int x, y; public uint data, flags, time; public UIntPtr extra; }
    [StructLayout(LayoutKind.Sequential)] internal struct Keyboard { public ushort key, scan; public uint flags, time; public UIntPtr extra; }
    [StructLayout(LayoutKind.Explicit)] internal struct Payload {
        [FieldOffset(0)] public Mouse mouse;
        [FieldOffset(0)] public Keyboard keyboard;
    }
    [StructLayout(LayoutKind.Sequential)] internal struct Input { public uint type; public Payload value; }
    [StructLayout(LayoutKind.Sequential)] internal struct ComboInfo {
        public int size; public Rect item, button; public int state; public IntPtr combo, edit, list;
    }
    [DllImport("user32.dll")] internal static extern bool SetProcessDPIAware();
    [DllImport("user32.dll")] internal static extern bool GetWindowRect(IntPtr hwnd, out Rect r);
    [DllImport("user32.dll")] internal static extern bool ClientToScreen(IntPtr hwnd, ref Point p);
    [DllImport("user32.dll")] internal static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] internal static extern uint GetDpiForWindow(IntPtr h);
    [DllImport("user32.dll")] internal static extern bool SetForegroundWindow(IntPtr hwnd);
    [DllImport("user32.dll")] internal static extern IntPtr WindowFromPoint(Point p);
    [DllImport("user32.dll")] internal static extern uint GetWindowThreadProcessId(IntPtr hwnd, out uint pid);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] internal static extern int GetClassName(IntPtr h, StringBuilder name, int size);
    [DllImport("user32.dll")] internal static extern IntPtr GetAncestor(IntPtr h, uint flag);
    [DllImport("user32.dll")] internal static extern int GetSystemMetrics(int index);
    [DllImport("user32.dll", SetLastError=true)] internal static extern uint SendInput(uint n, Input[] inputs, int size);
    [DllImport("user32.dll")] internal static extern bool GetComboBoxInfo(IntPtr h, ref ComboInfo info);
    [DllImport("user32.dll")] internal static extern IntPtr SendMessage(IntPtr h, uint msg, IntPtr index, out Rect r);
    [DllImport("user32.dll", SetLastError=true)] internal static extern IntPtr OpenInputDesktop(uint flags, bool inherit, uint access);
    [DllImport("user32.dll")] internal static extern bool CloseDesktop(IntPtr desktop);
    [DllImport("user32.dll", CharSet=CharSet.Unicode)] internal static extern bool GetUserObjectInformation(IntPtr h, int index, StringBuilder name, int size, out uint needed);
    [StructLayout(LayoutKind.Sequential)] struct GuiInfo {
        public uint size, flags; public IntPtr active, focus, capture, menu, move, caret; public Rect bounds;
    }
    [DllImport("user32.dll")] static extern bool GetGUIThreadInfo(uint tid, ref GuiInfo info);

    internal static bool Trace(Point point, int pid, string label)
    {
        IntPtr hit = WindowFromPoint(point), fg = GetForegroundWindow();
        uint hitPid, fgPid;
        uint tid = GetWindowThreadProcessId(hit, out hitPid);
        GetWindowThreadProcessId(fg, out fgPid);
        var cls = new StringBuilder(128); GetClassName(hit, cls, cls.Capacity);
        Rect r; GetWindowRect(hit, out r);
        var gui = new GuiInfo(); gui.size = (uint)Marshal.SizeOf(gui); GetGUIThreadInfo(tid, ref gui);
        Console.Error.WriteLine("{0} point={1},{2} hit={3} root={4} class={5} rect={6},{7},{8},{9} thread={10} pid={11} foreground={12}/{13} focus={14} dpi={15}",
            label,point.X,point.Y,hit,GetAncestor(hit,2),cls,r.left,r.top,r.right,r.bottom,tid,hitPid,fg,fgPid,gui.focus,GetDpiForWindow(hit));
        return hitPid == pid && fgPid == pid;
    }
    static void Emit(Input input)
    {
        if (SendInput(1,new Input[]{input},Marshal.SizeOf(typeof(Input))) != 1)
            throw new Exception("SendInput failed: " + Marshal.GetLastWin32Error());
    }
    static void MouseEvent(uint flags,int x,int y)
    {
        var input=new Input(); input.value.mouse.flags=flags; input.value.mouse.x=x; input.value.mouse.y=y; Emit(input);
    }
    internal static void Click(Point point, int pid, string label)
    {
        if (!Trace(point,pid,label)) throw new Exception("Unexpected input target or foreground");
        int x=(int)Math.Round((point.X-GetSystemMetrics(76))*65535.0/(GetSystemMetrics(78)-1));
        int y=(int)Math.Round((point.Y-GetSystemMetrics(77))*65535.0/(GetSystemMetrics(79)-1));
        MouseEvent(0xC001,x,y); Thread.Sleep(60);
        if (!Trace(point,pid,label+" before-down")) throw new Exception("Target changed before click");
        MouseEvent(2,0,0); MouseEvent(4,0,0); Thread.Sleep(180);
    }
    internal static void PopupKey(ushort key, int pid, IntPtr modal, IntPtr popup)
    {
        var foreground = GetForegroundWindow();
        uint owner;
        uint thread = GetWindowThreadProcessId(foreground, out owner);
        var gui = new GuiInfo(); gui.size = (uint)Marshal.SizeOf(gui);
        if (owner != pid || !GetGUIThreadInfo(thread, ref gui) || gui.focus == IntPtr.Zero)
            throw new Exception("No native keyboard focus in the product");
        var focusRoot = GetAncestor(gui.focus, 2);
        if (focusRoot != modal && focusRoot != popup) throw new Exception("Focus left the picker");
        Console.Error.WriteLine("Native key={0} foreground={1} focus={2} modal={3} popup={4}", key, foreground, gui.focus, modal, popup);
        var input = new Input(); input.type = 1; input.value.keyboard.key = key;
        if (key == 0x24 || key == 0x28) input.value.keyboard.flags = 1;
        Emit(input); input.value.keyboard.flags |= 2; Emit(input);
    }
    internal static void Text(string value,int pid)
    {
        foreach (char c in value) {
            uint foreground; GetWindowThreadProcessId(GetForegroundWindow(),out foreground);
            if (foreground!=pid) throw new Exception("Lost text target foreground");
            var input=new Input(); input.type=1; input.value.keyboard.scan=c;
            input.value.keyboard.flags=4; Emit(input); input.value.keyboard.flags=6; Emit(input);
        }
    }
}
