"""Build a temporary focused harness from the immutable candidate acceptance sources."""
import shutil
import sys
from pathlib import Path

product, dest, arm = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
assert arm in {"A", "B"}
dest.mkdir()
for name in ["windows_trial_isolation.ps1", "windows_trial_firewall.cpp", "windows_personal_fixtures.py"]:
    shutil.copyfile(product / "tests" / name, dest / name)
for name in ["DesktopInput.cs", "native-paths.ps1"]:
    shutil.copyfile(Path(__file__).with_name(name), dest / name)

def replace_once(source, old, new):
    if source.count(old) != 1:
        raise ValueError(f"Unexpected candidate at {old[:60]!r}")
    return source.replace(old, new)

# Validate inputs to the existing temporary C++ helper at the point of use.
isolation_file = dest / "windows_trial_isolation.ps1"
isolation = isolation_file.read_text(encoding="utf-8")
isolation = replace_once(isolation, "$source = Join-Path", "$source = Get-DiagnosticFile")
isolation = replace_once(isolation, "$toolchain = Join-Path $vs 'VC/Auxiliary/Build/vcvars64.bat'",
                         "$toolchain = Get-DiagnosticFile (Join-Path $vs 'VC/Auxiliary/Build') 'vcvars64.bat'")
isolation = replace_once(isolation, "$helper = Join-Path $Directory", "$helper = Get-DiagnosticChildPath $Directory")
isolation = replace_once(isolation, "        $command = ", """        $build = Get-DiagnosticFile $Directory 'compile.cmd'
        Add-Content -LiteralPath $env:DIAG_PATH_LOG -Value "cppOutput=$helper"
        $command = """)
isolation = replace_once(isolation, "            if ($process.ExitCode -ne 0)", """            Add-Content -LiteralPath $env:DIAG_PATH_LOG -Value "cppCompilerExit=$($process.ExitCode)"
            if ($process.ExitCode -ne 0)""")
isolation = replace_once(isolation, "    $start = [Diagnostics.ProcessStartInfo]", """    $helper = Get-DiagnosticFile $Directory 'trial-filter.exe'
    $manifest = Get-DiagnosticFile $Directory 'programs.txt'
    $start = [Diagnostics.ProcessStartInfo]""")
isolation_file.write_text(isolation, encoding="utf-8")

cs = (product / "tests/windows_trial_desktop.cs").read_text(encoding="utf-8")
# Both arms report the same geometry. Only the two selection clicks differ.
click = '        Click(handle, stack);'
native_center = '''        var box = stack.Current.BoundingRectangle;
        var comboPoint = new Point((int)(box.X + box.Width / 2), (int)(box.Y + box.Height / 2));'''
call = "                    SelectPython(handle, stack);"
if arm == "A":
    cs = replace_once(cs, click, native_center + '\n        DesktopInput.Trace(comboPoint, stack.Current.ProcessId, "combo");\n' + click)
    click = '        Click(popup, choice);'
    cs = replace_once(cs, click, '        Console.Error.WriteLine("UIA row rect=" + bounds);\n        DesktopInput.Trace(point, stack.Current.ProcessId, "Python");\n' + click)
    choose = call
else:
    methods = Path(__file__).with_name("keyboard-methods.inc").read_text(encoding="utf-8")
    cs = replace_once(cs, "    static bool PythonRowSelected", methods + "    static bool PythonRowSelected")
    choose = """                    ChooseByKeyboard(handle, stack, true);
                    ReportCreateState(dialog, stack, name, directory, create, args[3], args[2]);
                    if (create.Current.IsEnabled || ValueMatches(stack, "Python") == "yes" ||
                        CreateStatus(dialog, args[3], args[2]) != "missing-type")
                        throw new Exception("Escape did not preserve the untyped form");
                    ChooseByKeyboard(handle, stack, false);"""
cs = replace_once(cs, call, '                    Snapshot(handle, Path.Combine(Environment.GetEnvironmentVariable("DIAG_EVIDENCE"), "before-selection"));\n' + choose +
                  '\n                    Snapshot(handle, Path.Combine(Environment.GetEnvironmentVariable("DIAG_EVIDENCE"), "after-selection"));')
(dest / "windows_trial_desktop.cs").write_text(cs, encoding="utf-8")

ps = (product / "tests/windows_personal_desktop.ps1").read_text(encoding="utf-8")
ps = replace_once(ps, "$tests = $PSScriptRoot", "$tests = $PSScriptRoot\n. (Join-Path $tests 'native-paths.ps1')")
start = ps.index("    $source = (Get-Item -LiteralPath")
end = ps.index("    $acl = Get-Acl", start)
ps = ps[:start] + """    $sources = @(
        Get-DiagnosticFile $tests 'windows_trial_desktop.cs'
        Get-DiagnosticFile $tests 'DesktopInput.cs'
    )
    $options = @('/nologo', '/codepage:65001', '/target:exe', '/platform:x64', '/reference:System.Drawing.dll', '/reference:System.Windows.Forms.dll')
    $client = Invoke-DiagnosticCompiler (Join-Path $framework 'csc.exe') ($options + $references + $sources) $client $Evidence

""" + ps[end:]
ps = replace_once(ps, "$fixture = Join-Path", "$fixture = Get-DiagnosticFile")
ps = replace_once(ps, "$bundledPython = Join-Path $Bundle 'runtime/python.exe'",
                  "$bundledPython = Get-DiagnosticFile (Join-Path $Bundle 'runtime') 'python.exe'")
ps = replace_once(ps, "(Join-Path $root 'main.py')", "(Get-DiagnosticFile $root 'main.py')")
ps = replace_once(ps, "$exe = Join-Path $Bundle", "$exe = Get-DiagnosticFile $Bundle")
# Keep stdout from the selection observation out of Open-Trial's return value.
call = '& $client $picker.Id create-project $parent $NewProjectName'
ps = replace_once(ps, call, call + ' | ForEach-Object { Write-Host $_ }')
begin = ps.index('    $a = Open-Trial A')
end = ps.index('    $report.passed = $true', begin)
ps = ps[:begin] + '''    $first = Open-Trial New 'Copper garden' $false 'Greenhouse'
    $second = Open-Trial New 'Copper garden' $true 'Greenhouse'
    if (-not $first -or $first -ne $second) { throw 'New project draft identity changed after reopening' }
    Write-Host "verified firstDraft=$first reopenedDraft=$second starter=$($report.created_project.starter_output)"
    if ($isolation.Controller.HasExited) { throw 'Outbound isolation ended early' }
''' + ps[end:]
(dest / "focused.ps1").write_text(ps, encoding="utf-8")
