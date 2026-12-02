param(
    [Parameter(Mandatory)][string]$Bundle,
    [Parameter(Mandatory)][string]$SecondBundle,
    [Parameter(Mandatory)][string]$Evidence
)
$ErrorActionPreference = 'Stop'
$Bundle = (Get-Item -LiteralPath $Bundle).FullName
$SecondBundle = (Get-Item -LiteralPath $SecondBundle).FullName
if ($Bundle -eq $SecondBundle) { throw 'Pass two separate extractions of the original ZIP' }
$null = New-Item -ItemType Directory -Force -Path $Evidence
$Evidence = (Get-Item -LiteralPath $Evidence).FullName
$tests = (Get-Item -LiteralPath (Join-Path $PSScriptRoot '../../tests')).FullName
. (Join-Path $tests 'windows_trial_isolation.ps1')
$python = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
$observers = Join-Path $tests 'windows_trial_observations.py'
$scratch = Join-Path $env:RUNNER_TEMP ('sw008-desktop-' + [guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $scratch
$client = Join-Path $scratch 'desktop.exe'
$report = [ordered]@{ passed=$false; offline=$null; checks=@(); desktop='Windows shell open, Microsoft UI Automation, native window close'; update='No updater in this trial launcher' }
function Save-Report {
    $report | ConvertTo-Json -Depth 8 | Set-Content -Encoding utf8 -LiteralPath (Join-Path $Evidence 'report.json')
}

function Read-Drafts([string]$Location, [string]$Goal, [string]$State) {
    $database = Join-Path $Location 'TrialData/Demo Workspace/.auto-pm/continuity.db'
    $raw = & $python -I -B -X utf8 $observers records $database $Goal $State
    if ($LASTEXITCODE -ne 0) { throw "Unexpected ledger ($State): $Location" }
    return ($raw | ConvertFrom-Json)
}

function Open-Trial([string]$Location, [string]$Tag, [string]$Goal, [bool]$Reopen) {
    if ($Reopen) { $stage = "reopen-$Tag" } else { $stage = "first-$Tag" }
    $exe = (Get-Item -LiteralPath (Join-Path $Location 'SW008-Cockpit-Trial.exe')).FullName
    $start = [Diagnostics.ProcessStartInfo]::new($exe)
    $start.UseShellExecute = $true
    $start.Verb = 'open'
    $start.WorkingDirectory = $scratch
    $launcher = [Diagnostics.Process]::Start($start)
    $gui = $null
    try {
        $deadline = [DateTime]::UtcNow.AddSeconds(50)
        do {
            if ($launcher.HasExited) { throw "Launcher exited before GUI was ready: $($launcher.ExitCode)" }
            $gui = Get-CimInstance Win32_Process -Filter "ParentProcessId=$($launcher.Id)" |
                Where-Object { $_.Name -eq 'pythonw.exe' -and $_.ExecutablePath -eq (Join-Path $Location 'runtime/pythonw.exe') } |
                ForEach-Object { Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue } |
                Where-Object { $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle -eq '我的驾驶舱' } |
                Select-Object -First 1
            if ($gui) { break }
            Start-Sleep -Milliseconds 250
        } while ([DateTime]::UtcNow -lt $deadline)
        if (-not $gui) { throw "Native Qt cockpit window unavailable for $stage" }
        if ($Reopen) {
            $row = Read-Drafts $Location $Goal 'saved'
            # The initial snapshot is asynchronous. Wait for the normal refresh and paint.
            Start-Sleep -Seconds 6
            & $client $gui.Id capture (Join-Path $Evidence $stage)
            if ($LASTEXITCODE -ne 0) { throw "Capturing reopened GUI failed: $stage" }
        } else {
            $null = Read-Drafts $Location $Goal 'empty'
            & $client $gui.Id save $Goal
            if ($LASTEXITCODE -ne 0) { throw "Native GUI draft input failed: $stage" }
            Start-Sleep -Milliseconds 800
            $row = Read-Drafts $Location $Goal 'saved'
        }
        if (-not $gui.CloseMainWindow()) { throw 'Native window did not accept a normal close request' }
        if (-not $launcher.WaitForExit(15000) -or $launcher.ExitCode -ne 0) { throw 'Launcher did not exit normally' }
        if (-not $gui.WaitForExit(1500)) { throw 'GUI stayed alive after closing' }
        $stopped = Assert-TrialStopped -Bundle $Location
        $report.checks += [pscustomobject]@{
            stage=$stage; request_id=$row.request_id; objective=$row.objective; gui_pid=$gui.Id; launcher_pid=$launcher.Id
            exit_code=$launcher.ExitCode; after_close=$stopped; executable_sha256=(Get-FileHash -LiteralPath $exe).Hash
        }
        Save-Report
        return $row.request_id
    } catch {
        if ($gui -and -not $gui.HasExited) {
            & $client $gui.Id capture (Join-Path $Evidence ("failed-" + $stage))
        }
        throw
    } finally {
        if (-not $launcher.HasExited) { $launcher.Kill($true); $null = $launcher.WaitForExit(5000) }
        $startup = Join-Path $Location 'TrialData/startup.log'
        if (Test-Path -LiteralPath $startup) { Copy-Item -LiteralPath $startup -Destination (Join-Path $Evidence "$stage-startup.log") }
        $launcher.Dispose()
    }
}

function Visible-Draft([string]$Tag, [string]$Expected, [string]$Other) {
    $result = & $python -I -B -X utf8 $observers visible $Evidence $Tag $Expected $Other
    if ($LASTEXITCODE -eq 0) { return $result }
    return $null
}

$isolation = $null
$previousWorkspace = $env:AUTO_PM_WORKSPACE
try {
    foreach ($root in $Bundle, $SecondBundle) {
        if (Test-Path -LiteralPath (Join-Path $root 'TrialData')) { throw "Expected a new ZIP extraction: $root" }
    }
    $framework = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319'
    $references = @('UIAutomationClient.dll','UIAutomationTypes.dll','WindowsBase.dll') | ForEach-Object {
        '/reference:' + (Get-Item -LiteralPath (Join-Path $framework "WPF/$_")).FullName
    }
    $source = (Get-Item -LiteralPath (Join-Path $tests 'windows_trial_desktop.cs')).FullName
    & (Join-Path $framework 'csc.exe') /nologo /codepage:65001 /target:exe /platform:x64 "/out:$client" /reference:System.Drawing.dll @references $source
    if ($LASTEXITCODE -ne 0) { throw 'Native desktop acceptance client failed to compile' }
    $env:AUTO_PM_WORKSPACE = Join-Path $scratch 'unrelated-project'
    $null = New-Item -ItemType Directory -Path $env:AUTO_PM_WORKSPACE
    $foreign = Join-Path $env:AUTO_PM_WORKSPACE 'existing.txt'
    'synthetic unchanged' | Set-Content -Encoding ascii -LiteralPath $foreign
    $before = (Get-FileHash -LiteralPath $foreign).Hash
    $isolation = Enable-TrialFirewall -Bundles @($Bundle, $SecondBundle)
    $report.offline = $isolation | Select-Object Group,Rules,Profiles,Executables,Probes,Control
    Save-Report
    $firstGoal = 'Silver maple'
    $secondGoal = 'Blue ocean'
    $a = Open-Trial $Bundle A $firstGoal $false
    $b = Open-Trial $SecondBundle B $secondGoal $false
    if (-not $a -or -not $b -or $a -eq $b) { throw 'The independent trials must have distinct request IDs' }
    if ((Open-Trial $Bundle A $firstGoal $true) -ne $a) { throw 'First request ID changed after reopening' }
    if ((Open-Trial $SecondBundle B $secondGoal $true) -ne $b) { throw 'Second request ID changed after reopening' }
    if ((Get-FileHash -LiteralPath $foreign).Hash -ne $before -or @(Get-ChildItem -LiteralPath $env:AUTO_PM_WORKSPACE -Force).Count -ne 1) {
        throw 'Existing user fixture changed'
    }
    if ($isolation.Controller.HasExited) { throw 'The outbound isolation ended before the GUI checks completed' }
    Disable-TrialFirewall $isolation
    $isolation = $null

    # Plain QML Text labels might be absent from a UIA tree. Verify the visible
    # reopened row from native pixels in this case, separately from SQLite.
    $winps = Join-Path $env:WINDIR 'System32/WindowsPowerShell/v1.0/powershell.exe'
    & $winps -NoProfile -NonInteractive -File (Join-Path $tests 'windows_trial_ocr.ps1') -Directory $Evidence
    $visibleA = Visible-Draft A $firstGoal $secondGoal
    $visibleB = Visible-Draft B $secondGoal $firstGoal
    if (-not $visibleA -or -not $visibleB) {
        # CPU OCR runs only in a disposable verification venv, never inside the customer bundle.
        $ocrEnv = Join-Path $scratch 'ocr-venv'
        & $python -I -m venv $ocrEnv
        if ($LASTEXITCODE -ne 0) { throw 'Failed to prepare local fallback OCR' }
        $ocrPython = Join-Path $ocrEnv 'Scripts/python.exe'
        & $ocrPython -m pip install --disable-pip-version-check --quiet rapidocr-onnxruntime==1.4.4
        if ($LASTEXITCODE -ne 0) { throw 'Local fallback OCR unavailable' }
        & $ocrPython -I -B -X utf8 $observers ocr $Evidence
        if ($LASTEXITCODE -ne 0) { throw 'Local fallback OCR failed' }
        $visibleA = Visible-Draft A $firstGoal $secondGoal
        $visibleB = Visible-Draft B $secondGoal $firstGoal
    }
    if (-not $visibleA -or -not $visibleB) { throw 'Could not verify both saved draft rows visibly after reopening' }
    $report.visible = @($visibleA, $visibleB)
    $report.passed = $true
} catch {
    $report.error = $_.Exception.Message
    throw
} finally {
    $env:AUTO_PM_WORKSPACE = $previousWorkspace
    try { Disable-TrialFirewall $isolation } finally { Save-Report }
}
