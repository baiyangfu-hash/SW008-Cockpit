"""Build a temporary focused harness from the immutable candidate acceptance sources."""
import shutil
import sys
from pathlib import Path

product, dest, arm = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
assert arm in {"A", "B"}
dest.mkdir()
for name in ["windows_trial_isolation.ps1", "windows_trial_firewall.cpp", "windows_personal_fixtures.py"]:
    shutil.copyfile(product / "tests" / name, dest / name)
shutil.copyfile(Path(__file__).with_name("DesktopInput.cs"), dest / "DesktopInput.cs")

def replace_once(source, old, new):
    if source.count(old) != 1:
        raise ValueError(f"Unexpected candidate at {old[:60]!r}")
    return source.replace(old, new)

cs = (product / "tests/windows_trial_desktop.cs").read_text(encoding="utf-8")
# Both arms report the same geometry. Only the two selection clicks differ.
click = '        Click(handle, stack);'
native_center = '''        var box = stack.Current.BoundingRectangle;
        var comboPoint = new Point((int)(box.X + box.Width / 2), (int)(box.Y + box.Height / 2));'''
cs = replace_once(cs, click, native_center + '\n' + (
    '        DesktopInput.Trace(comboPoint, stack.Current.ProcessId, "combo");\n' + click
    if arm == "A" else '        DesktopInput.Click(comboPoint, stack.Current.ProcessId, "combo");'))
click = '        Click(popup, choice);'
cs = replace_once(cs, click, '        Console.Error.WriteLine("UIA row rect=" + bounds);\n' + (
    '        DesktopInput.Trace(point, stack.Current.ProcessId, "Python");\n' + click
    if arm == "A" else '        DesktopInput.Click(point, stack.Current.ProcessId, "Python");'))
call = "                    SelectPython(handle, stack);"
cs = replace_once(cs, call, '                    Snapshot(handle, Path.Combine(Environment.GetEnvironmentVariable("DIAG_EVIDENCE"), "before-selection"));\n' + call +
                  '\n                    Snapshot(handle, Path.Combine(Environment.GetEnvironmentVariable("DIAG_EVIDENCE"), "after-selection"));')
(dest / "windows_trial_desktop.cs").write_text(cs, encoding="utf-8")

ps = (product / "tests/windows_personal_desktop.ps1").read_text(encoding="utf-8")
ps = replace_once(ps, '@references $source', '@references /reference:System.Windows.Forms.dll $source (Join-Path $tests "DesktopInput.cs")')
# Keep stdout from the selection observation out of Open-Trial's return value.
call = '& $client $picker.Id create-project $parent $NewProjectName'
ps = replace_once(ps, call, call + ' | ForEach-Object { Write-Host $_ }')
begin = ps.index('    $a = Open-Trial A')
end = ps.index('    $report.passed = $true', begin)
ps = ps[:begin] + '''    $first = Open-Trial New 'Copper garden' $false 'Greenhouse'
    $second = Open-Trial New 'Copper garden' $true 'Greenhouse'
    if (-not $first -or $first -ne $second) { throw 'New project draft identity changed after reopening' }
    if ($isolation.Controller.HasExited) { throw 'Outbound isolation ended early' }
''' + ps[end:]
(dest / "focused.ps1").write_text(ps, encoding="utf-8")
