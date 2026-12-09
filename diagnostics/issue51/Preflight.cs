using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;
using System.Windows.Forms;

internal static class Preflight
{
    static void Fixture(string dir)
    {
        var form=new Form { Text="SW008 synthetic input check", TopMost=true, ClientSize=new Size(340,150), StartPosition=FormStartPosition.CenterScreen };
        var combo=new ComboBox { Left=16,Top=10,Width=250,DropDownStyle=ComboBoxStyle.DropDownList };
        combo.Items.AddRange(new string[]{"Initial","Selected"}); combo.SelectedIndex=0;
        var edit=new TextBox { Left=16,Top=55,Width=250 }; var button=new Button { Left=16,Top=95,Text="Record" };
        bool committed=false;
        combo.SelectionChangeCommitted += delegate { committed=combo.SelectedIndex==1; };
        button.Click += delegate { File.WriteAllText(Path.Combine(dir,"received.txt"), committed+"|"+combo.SelectedIndex+"|"+edit.Text); };
        form.Controls.AddRange(new Control[]{combo,edit,button});
        form.Shown += delegate { form.Activate(); File.WriteAllLines(Path.Combine(dir,"controls.txt"),new string[]{form.Handle.ToString(),combo.Handle.ToString(),edit.Handle.ToString(),button.Handle.ToString()}); };
        Application.Run(form);
    }
    static Point Center(IntPtr h)
    {
        DesktopInput.Rect r;
        if(!DesktopInput.GetWindowRect(h,out r)) throw new Exception("Missing control geometry");
        return new Point((r.left+r.right)/2,(r.top+r.bottom)/2);
    }
    [STAThread] static int Main(string[] args)
    {
        DesktopInput.SetProcessDPIAware();
        try {
            if(args[0]=="fixture"){ Fixture(args[1]); return 0; }
            var d=DesktopInput.OpenInputDesktop(0,false,1);
            if(d==IntPtr.Zero) throw new Exception("Input desktop unavailable: "+Marshal.GetLastWin32Error());
            try { var n=new StringBuilder(256); uint needed; if(!DesktopInput.GetUserObjectInformation(d,2,n,512,out needed)) throw new Exception("Cannot identify input desktop");
                Console.WriteLine("desktop="+n+" session="+Process.GetCurrentProcess().SessionId); }
            finally { DesktopInput.CloseDesktop(d); }
            string dir=args[1]; var proc=Process.Start(typeof(Preflight).Assembly.Location,"fixture \""+dir+"\"");
            try {
                var names=Path.Combine(dir,"controls.txt"); var end=DateTime.UtcNow.AddSeconds(8);
                while(!File.Exists(names) && DateTime.UtcNow<end) Thread.Sleep(80);
                var handles=Array.ConvertAll(File.ReadAllLines(names),s=>new IntPtr(long.Parse(s)));
                DesktopInput.SetForegroundWindow(handles[0]); Thread.Sleep(180);
                DesktopInput.Click(Center(handles[1]),proc.Id,"combo");
                var info=new DesktopInput.ComboInfo(); info.size=Marshal.SizeOf(info);
                if(!DesktopInput.GetComboBoxInfo(handles[1],ref info)) throw new Exception("Missing dropdown");
                DesktopInput.Rect row;
                if(DesktopInput.SendMessage(info.list,0x198,new IntPtr(1),out row).ToInt64()<0) throw new Exception("Missing row");
                var pt=new Point((row.left+row.right)/2,(row.top+row.bottom)/2);
                if(!DesktopInput.ClientToScreen(info.list,ref pt)) throw new Exception("No row coordinates");
                DesktopInput.Click(pt,proc.Id,"second-row"); DesktopInput.Click(Center(handles[2]),proc.Id,"edit");
                string token=Guid.NewGuid().ToString("N").Substring(0,8); DesktopInput.Text(token,proc.Id);
                DesktopInput.Click(Center(handles[3]),proc.Id,"record");
                string actual=File.ReadAllText(Path.Combine(dir,"received.txt"));
                if(actual!="True|1|"+token) throw new Exception("Target did not receive all input: "+actual);
                Console.WriteLine("Preflight passed: committed second row, matching challenge text, Record click"); return 0;
            } finally { if(!proc.HasExited) { proc.Kill(); proc.WaitForExit(2000); } proc.Dispose(); }
        } catch(Exception e){ Console.Error.WriteLine(e); return 1; }
    }
}
