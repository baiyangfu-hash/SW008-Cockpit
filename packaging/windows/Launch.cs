using System;
using System.Collections;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

internal static class Launch
{
    [STAThread]
    private static int Main()
    {
        try
        {
            string bundle = AppDomain.CurrentDomain.BaseDirectory;
            string data = Path.Combine(bundle, "TrialData");
            Directory.CreateDirectory(data);
            string runtime = Path.Combine(bundle, "runtime");
            var start = new ProcessStartInfo(Path.Combine(runtime, "pythonw.exe"),
                "-I -B \"" + Path.Combine(bundle, "trial_gui.py") + "\"");
            start.WorkingDirectory = data;
            start.UseShellExecute = false;
            var remove = new System.Collections.Generic.List<string>();
            foreach (DictionaryEntry item in start.EnvironmentVariables)
            {
                string name = ((string)item.Key).ToUpperInvariant();
                if (name.StartsWith("AUTO_PM_") || name == "PYTHONHOME" || name == "PYTHONPATH"
                    || name.StartsWith("QT_") || name.StartsWith("QML"))
                    remove.Add((string)item.Key);
            }
            foreach (string name in remove) start.EnvironmentVariables.Remove(name);
            foreach (string name in new[] {"APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME"})
                start.EnvironmentVariables[name] = data;
            using (var process = Process.Start(start))
            {
                process.WaitForExit();
                if (process.ExitCode != 0) throw new InvalidOperationException("GUI exit code " + process.ExitCode);
            }
            return 0;
        }
        catch (Exception error)
        {
            MessageBox.Show("The Cockpit trial could not start or shut down normally. "
                + "See TrialData\\startup.log if present.\r\n" + error.Message, "SW008 Cockpit Trial",
                MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
