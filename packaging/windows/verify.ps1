param([Parameter(Mandatory)][string]$Bundle)
$ErrorActionPreference = 'Stop'
$Bundle = (Resolve-Path -LiteralPath $Bundle).Path
$exe = Join-Path $Bundle 'SW008-Cockpit-Trial.exe'
$data = Join-Path $Bundle 'TrialData'
$demo = Join-Path $data 'Demo Workspace'
$dummy = Join-Path $env:RUNNER_TEMP 'Existing Cockpit Fixture'
$bin = Join-Path $dummy 'bin'
$null = New-Item -ItemType Directory -Path "$dummy/profile/auto-pm", "$dummy/project", $bin -Force
$preference = "$dummy/profile/auto-pm/.auto-pm-workspace"
Set-Content -Encoding ascii -LiteralPath $preference -Value "$dummy/project" -NoNewline
Set-Content -Encoding ascii -LiteralPath "$dummy/project/do-not-modify.txt" -Value 'keep'
function Fingerprint {
    @(Get-ChildItem -File -Recurse -Force "$dummy/profile", "$dummy/project" | Sort-Object FullName |
        ForEach-Object { $_.FullName + ':' + (Get-FileHash -LiteralPath $_.FullName).Hash }) -join ';'
}
$before = Fingerprint
$env:APPDATA = "$dummy/profile"
$env:LOCALAPPDATA = "$dummy/profile"
$env:AUTO_PM_WORKSPACE = "$dummy/project"
$env:AUTO_PM_CALLER_CWD = "$dummy/project"
$env:PATH = "$bin;$env:WINDIR/System32;$env:WINDIR"
$env:SW008_FIXTURE_MARKER = "$dummy/probe-pid"
$stub = Join-Path $dummy 'Stub.cs'
@'
using System;
using System.Diagnostics;
using System.IO;
using System.Threading;
internal static class Stub {
    static void Main() {
        if (Path.GetFileNameWithoutExtension(Process.GetCurrentProcess().MainModule.FileName) == "git")
            Console.WriteLine("https://github.com/example/synthetic.git");
        else {
            File.WriteAllText(Environment.GetEnvironmentVariable("SW008_FIXTURE_MARKER"),
                Process.GetCurrentProcess().Id.ToString());
            Thread.Sleep(25000);
        }
    }
}
'@ | Set-Content -Encoding ascii -LiteralPath $stub
$compiler = "$env:WINDIR/Microsoft.NET/Framework64/v4.0.30319/csc.exe"
& $compiler /nologo "/out:$bin/git.exe" $stub
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Copy-Item -LiteralPath "$bin/git.exe" -Destination "$bin/gh.exe"
function Await([scriptblock]$condition, [int]$seconds) {
    $end = [DateTime]::UtcNow.AddSeconds($seconds)
    do {
        $value = & $condition
        if ($value) { return $value }
        Start-Sleep -Milliseconds 80
    } while ([DateTime]::UtcNow -lt $end)
    throw "Timed out: $condition"
}
function Run-Window([bool]$expectProbe) {
    $launcher = Start-Process -FilePath $exe -WorkingDirectory "$dummy/project" -PassThru
    $gui = $null
    try {
        $gui = Await {
            Get-CimInstance Win32_Process -Filter "ParentProcessId=$($launcher.Id)" |
                Where-Object Name -eq 'pythonw.exe' |
                ForEach-Object { Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue } |
                Where-Object { $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle -eq '我的驾驶舱' }
        } 24
        if ($expectProbe) {
            $probe = Await {
                if (Test-Path -LiteralPath $env:SW008_FIXTURE_MARKER) {
                    $value = Get-Content -LiteralPath $env:SW008_FIXTURE_MARKER -Raw
                    if ($value -match '^[1-9]\d*$') { Get-Process -Id ([int]$value) -ErrorAction SilentlyContinue }
                }
            } 4
        } elseif (Test-Path $env:SW008_FIXTURE_MARKER) { throw 'First launch unexpectedly reached gh' }
        if (-not $gui.CloseMainWindow()) { throw 'Unable to close the native Qt window' }
        if (-not $launcher.WaitForExit(3500) -or $launcher.ExitCode -ne 0) { throw 'Launcher did not exit normally' }
        if (-not $gui.WaitForExit(300)) { throw 'GUI stayed alive after close' }
        if ($expectProbe -and -not $probe.WaitForExit(300)) { throw 'GitHub probe survived window close' }
    } finally {
        if ($null -ne $gui -and -not $gui.HasExited) { Stop-Process -Id $gui.Id -Force }
        if (-not $launcher.HasExited) { Stop-Process -Id $launcher.Id -Force }
    }
}
Run-Window $false
if (-not (Test-Path -LiteralPath "$demo/试用工程/.copier-answers.yml")) { throw 'Trial project missing' }
$trialMarker = "$demo/test-reopen-marker.txt"
Set-Content -Encoding ascii -LiteralPath $trialMarker -Value 'keep on reopen'
$null = New-Item -ItemType Directory -Path "$demo/.git"
Run-Window $true
if ((Get-Content -LiteralPath $trialMarker) -ne 'keep on reopen') { throw 'Trial data not retained' }
if ((Fingerprint) -cne $before) { throw 'Existing profile or project changed' }
'PASS: real bundled launcher, native GUI window, isolated first use and reopening, and real GitHub child exit'
