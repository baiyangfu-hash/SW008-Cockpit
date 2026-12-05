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
            string local = Environment.GetEnvironmentVariable("LOCALAPPDATA");
            if (String.IsNullOrEmpty(local) || !Path.IsPathRooted(local))
                local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string data = Directory.CreateDirectory(Path.Combine(local, "auto-pm", "launcher")).FullName;
            string runtime = Path.Combine(bundle, "runtime");
            var start = new ProcessStartInfo(Path.Combine(runtime, "pythonw.exe"),
                "-I -B -X utf8 \"" + Path.Combine(bundle, "trial_gui.py") + "\"");
            start.WorkingDirectory = data;
            start.UseShellExecute = false;
            var remove = new List<string>();
            foreach (DictionaryEntry item in start.EnvironmentVariables)
            {
                string key = ((string)item.Key).ToUpperInvariant();
                // Keep the caller's identity even when clearing workspace overrides.
                if (key == "AUTO_PM_AGENT") continue;
                if (key.StartsWith("AUTO_PM_") || key.StartsWith("GIT_") ||
                    key.StartsWith("PYTHON") || key.StartsWith("QT_") || key.StartsWith("QML"))
                    remove.Add((string)item.Key);
            }
            foreach (string key in remove) start.EnvironmentVariables.Remove(key);
            start.EnvironmentVariables["LOCALAPPDATA"] = local;
            start.EnvironmentVariables["PATH"] = String.Join(";", new[] {
                Path.Combine(bundle, "git", "cmd"), runtime, start.EnvironmentVariables["PATH"]
            });
            start.EnvironmentVariables["GIT_TERMINAL_PROMPT"] = "0";
            using (var process = Process.Start(start))
            {
                process.WaitForExit();
                if (process.ExitCode != 0)
                {
                    string message = "GUI exit code " + process.ExitCode
                        + " (0x" + process.ExitCode.ToString("X8") + ")";
                    File.AppendAllText(Path.Combine(data, "startup.log"), message + Environment.NewLine);
                    throw new InvalidOperationException(message);
                }
            }
            return 0;
        }
        catch (Exception error)
        {
            MessageBox.Show("无法启动或正常关闭驾驶舱。请确认已完整解压，并查看 %LOCALAPPDATA%\\auto-pm\\launcher\\startup.log。\r\n" + error.Message,
                "SW008 驾驶舱", MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
