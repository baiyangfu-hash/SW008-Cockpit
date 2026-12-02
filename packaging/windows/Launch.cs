using System;
using System.Collections;
using System.Collections.Generic;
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
            string data = Directory.CreateDirectory(Path.Combine(bundle, "TrialData")).FullName;
            string runtime = Path.Combine(bundle, "runtime");
            var start = new ProcessStartInfo(Path.Combine(runtime, "pythonw.exe"),
                "-I -B -X utf8 \"" + Path.Combine(bundle, "trial_gui.py") + "\"");
            start.WorkingDirectory = data;
            start.UseShellExecute = false;
            var remove = new List<string>();
            foreach (DictionaryEntry item in start.EnvironmentVariables)
            {
                string key = ((string)item.Key).ToUpperInvariant();
                if (key.StartsWith("AUTO_PM_") || key.StartsWith("GIT_") ||
                    key.StartsWith("PYTHON") || key.StartsWith("QT_") || key.StartsWith("QML"))
                    remove.Add((string)item.Key);
            }
            foreach (string key in remove) start.EnvironmentVariables.Remove(key);
            foreach (string key in new[] {"APPDATA", "LOCALAPPDATA", "USERPROFILE", "HOME"})
                start.EnvironmentVariables[key] = data;
            start.EnvironmentVariables["PATH"] = String.Join(";", new[] {
                Path.Combine(bundle, "git", "cmd"), runtime, Environment.SystemDirectory,
                Environment.GetFolderPath(Environment.SpecialFolder.Windows)
            });
            start.EnvironmentVariables["GIT_CONFIG_NOSYSTEM"] = "1";
            start.EnvironmentVariables["GIT_TERMINAL_PROMPT"] = "0";
            using (var process = Process.Start(start))
            {
                process.WaitForExit();
                if (process.ExitCode != 0) throw new InvalidOperationException("GUI exit code " + process.ExitCode);
            }
            return 0;
        }
        catch (Exception error)
        {
            MessageBox.Show("无法启动或正常关闭驾驶舱。请确认已完整解压到可写目录，并查看 TrialData\\startup.log。\r\n" + error.Message,
                "SW008 驾驶舱", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
