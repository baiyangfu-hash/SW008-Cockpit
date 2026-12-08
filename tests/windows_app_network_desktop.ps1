[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Bundle,
    [Parameter(Mandatory)][string]$Evidence
)
$ErrorActionPreference = 'Stop'
$Bundle = (Get-Item -LiteralPath $Bundle).FullName
$Evidence = [IO.Directory]::CreateDirectory($Evidence).FullName
$tests = $PSScriptRoot
. (Join-Path $tests 'windows_app_network_evidence.ps1')
. (Join-Path $tests 'windows_trial_isolation.ps1')
$hostPython = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
$bundledPython = Join-Path $Bundle 'runtime/python.exe'
$fixture = Join-Path $tests 'windows_personal_fixtures.py'
$observers = Join-Path $tests 'windows_trial_observations.py'
$scratch = [IO.Directory]::CreateDirectory((Join-Path $env:RUNNER_TEMP ('desktop-' + [guid]::NewGuid().ToString('N')))).FullName
$client = Join-Path $scratch 'desktop.exe'
$report = [ordered]@{
    schema_version='sw008-app-network.v1'; utc_start=[datetime]::UtcNow.ToString('o')
    product_commit='d346137ca88f5deffb4bfb5309b4f7c952b818d5'; zip_sha256=$env:QUALIFIED_ZIP_SHA
    evidence_revision=$env:GITHUB_SHA; runner=$env:ImageVersion; os=[Environment]::OSVersion.VersionString
    verdict='NO_VERDICT'; gui_subject='A: saved planning draft'; cli_subject='order: separate parked synthetic work order'; gui_parked_order='NOT_TESTED'
    entry='ShellExecute Open'; run_id=$env:GITHUB_RUN_ID; network=@(); phase='online'
    filtered_images=@(); uncovered_images=@(); process_trace_verified=$false
     passed=$false; offline=$null; checks=@()
    created_project=[ordered]@{ template='python-starter'; checks=@() }
    profiles='Two clone profiles and a third new-project profile under one disposable Windows runner account'
    desktop='ShellExecute Open, native folder picker and Qt window; independent installed CLI observer'
}

function Save-Report {
    $report | ConvertTo-Json -Depth 8 | Set-Content -Encoding utf8 -LiteralPath (Join-Path $Evidence 'report.json')
}

function Read-Drafts([string]$Root, [string]$Goal) {
    $projectJson = & $bundledPython -I -B -X utf8 -m auto_pm -w $Root project list --json
    if ($LASTEXITCODE -ne 0) { throw "Installed CLI failed to locate the registered checkout" }
    $projects = @(($projectJson -join "`n") | ConvertFrom-Json)
    if ($projects.Count -ne 1 -or -not $projects[0].project_id) { throw "Expected one project in $Root" }
    $projectId = $projects[0].project_id
    $json = & $bundledPython -I -B -X utf8 -m auto_pm -w $Root pm drafts --project-id $projectId
    if ($LASTEXITCODE -ne 0) { throw "Installed CLI failed to read drafts from $Root" }
    $payload = $json -join "`n" | ConvertFrom-Json
    if ($payload.project_id -ne $projectId -or $payload.schema_version -ne 'pm-planning-drafts.v1') {
        throw 'CLI did not resolve the selected project'
    }
    $rows = @($payload.drafts)
    if (-not $Goal -and -not $rows.Count) { return $null }
    if (-not $Goal -or $rows.Count -ne 1 -or $rows[0].draft.objective -cne $Goal -or -not $rows[0].draft.request_id) {
        throw "Unexpected drafts for profile at $Root"
    }
    return $rows[0].draft.request_id
}

function Wait-Window($Launcher, [string]$Title) {
    $deadline = [DateTime]::UtcNow.AddSeconds(55)
    do {
        if ($Launcher.HasExited) { throw "Launcher exited before '$Title' appeared ($($Launcher.ExitCode))" }
        $found = Get-CimInstance Win32_Process -Filter "ParentProcessId=$($Launcher.Id)" |
            Where-Object { $_.Name -eq 'pythonw.exe' -and $_.ExecutablePath -eq (Join-Path $Bundle 'runtime/pythonw.exe') } |
            ForEach-Object { Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue } |
            Where-Object { $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle -eq $Title } |
            Select-Object -First 1
        if ($found) { return $found }
        Start-Sleep -Milliseconds 250
    } while ([DateTime]::UtcNow -lt $deadline)
    throw "Missing native window '$Title'"
}

function Open-Trial([string]$Tag, [string]$Goal, [bool]$Reopen, [string]$NewProjectName='') {
    $stage = if ($Reopen) { "reopen-$Tag" } else { "first-$Tag" }
    if ($report.phase -eq 'recovered') { $stage = "recovered-$stage" }
    $profile = Join-Path $scratch "profile-$Tag"
    $env:USERPROFILE = [IO.Directory]::CreateDirectory($profile).FullName
    $env:HOME = $env:USERPROFILE
    $env:LOCALAPPDATA = [IO.Directory]::CreateDirectory((Join-Path $profile 'AppData/Local')).FullName
    $env:APPDATA = [IO.Directory]::CreateDirectory((Join-Path $profile 'AppData/Roaming')).FullName
    $root = Join-Path $scratch "$Tag/同名 工程"
    if ($NewProjectName) {
        $parent = [IO.Directory]::CreateDirectory((Join-Path $scratch 'Created projects')).FullName
        if (-not $Reopen -and @(Get-ChildItem -Force -LiteralPath $parent).Count -ne 0) {
            throw 'New project requires an empty test destination'
        }
    }
    $exe = Join-Path $Bundle 'SW008-Cockpit-Trial.exe'
    $start = [Diagnostics.ProcessStartInfo]::new($exe)
    $start.UseShellExecute = $true
    $start.Verb = 'open'
    $start.WorkingDirectory = $scratch
    $launcher = [Diagnostics.Process]::Start($start)
    $gui = $null
    try {
        if (-not $Reopen) {
            $picker = Wait-Window $launcher '选择工程'
            if ($NewProjectName) {
                & $client $picker.Id create-project $parent $NewProjectName
            } else {
                & $client $picker.Id open-project $root
            }
            if ($LASTEXITCODE -ne 0) { throw "Could not select the project: $stage" }
        }
        $gui = Wait-Window $launcher '我的驾驶舱'
        $null = $gui.Handle   # Keep the original GUI process available for exit-code diagnostics.
        if ($NewProjectName) {
            $created = @(Get-ChildItem -Directory -LiteralPath $parent)
            if ($created.Count -ne 1 -or -not $created[0].Name.EndsWith("_$NewProjectName")) {
                throw 'The new-project form did not create exactly one named project'
            }
            $root = $created[0].FullName
            if (-not (Test-Path -LiteralPath (Join-Path $root '.copier-answers.yml') -PathType Leaf)) {
                throw 'Generated project metadata missing'
            }
            $starter = & $bundledPython -I -B -X utf8 (Join-Path $root 'main.py')
            if ($LASTEXITCODE -ne 0 -or $starter -notmatch '^SW-\d{4}-\d{3,} ready$') {
                throw 'Generated starter failed to run'
            }
            $report.created_project.starter_output = $starter
        }
        if (-not $Reopen) {
            $null = Read-Drafts $root ''
            & $client $gui.Id save $Goal
            if ($LASTEXITCODE -ne 0) { throw "Could not save native UI draft: $stage" }
            Start-Sleep -Milliseconds 800
            if ($Tag -eq 'A') {
                & $client $gui.Id invalid-project (Join-Path $scratch 'does-not-exist')
                if ($LASTEXITCODE -ne 0) { throw 'Failed switch did not retain the previous checkout' }
                $report.invalid_switch_rejected = $true
            }
        } else {
            Start-Sleep -Seconds 6
            & $client $gui.Id capture (Join-Path $Evidence $stage)
            if ($LASTEXITCODE -ne 0) { throw "Could not capture reopened GUI: $stage" }
        }
        $requestId = Read-Drafts $root $Goal
        $beforeStatus = & $bundledPython -I -B -X utf8 -m auto_pm -w $root studio status
        if ($LASTEXITCODE -ne 0) { throw "Unable to read studio state for $stage" }
        $beforeClose = $beforeStatus -join "`n" | ConvertFrom-Json
        $expected = if ($Reopen) { 'PAUSED' } else { 'ACTIVE' }
        if ($beforeClose.mode -ne $expected -or $beforeClose.windows -ne 1) {
            throw "Unexpected studio state with a visible desktop window: $beforeStatus"
        }
        if (-not $gui.CloseMainWindow()) { throw 'Normal window close refused' }
        if (-not $launcher.WaitForExit(15000)) {
            $gui.Refresh()
            if ($gui.HasExited) {
                throw ("{0}: launcher still open after GUI exit {1} (0x{1:X8})" -f $stage, $gui.ExitCode)
            }
            throw ("${stage}: GUI still active after normal close (PID {0}, title '{1}')" -f $gui.Id, $gui.MainWindowTitle)
        }
        if ($launcher.ExitCode -ne 0) { throw ("${stage}: launcher exited with {0}" -f $launcher.ExitCode) }
        if (-not $gui.WaitForExit(1500)) { throw 'GUI process survived normal close' }
        $afterStatus = & $bundledPython -I -B -X utf8 -m auto_pm -w $root studio status
        if ($LASTEXITCODE -ne 0) { throw "Unable to read state after closing $stage" }
        $afterClose = $afterStatus -join "`n" | ConvertFrom-Json
        if ($afterClose.mode -ne 'PAUSED' -or $afterClose.windows -ne 0) {
            throw "Closing the last desktop window did not pause this studio: $afterStatus"
        }
        $check = [pscustomobject]@{
            phase=$report.phase; stage=$stage; request_id=$requestId; objective=$Goal; project=$root
            executable_sha256=(Get-FileHash -LiteralPath $exe).Hash; gui_pid=$gui.Id
            exit_code=$launcher.ExitCode; after_close=(Assert-TrialStopped -Bundle $Bundle)
            studio_before_close=$beforeClose.mode; studio_after_close=$afterClose.mode
        }
        if ($NewProjectName) {
            $report.created_project.checks += $check
        } else {
            $report.checks += $check
        }
        Save-Report
        return $requestId
    } catch {
        if ($gui -and -not $gui.HasExited) { & $client $gui.Id capture (Join-Path $Evidence "failed-$stage") }
        throw
    } finally {
        if (-not $launcher.HasExited) { $launcher.Kill($true); $null = $launcher.WaitForExit(5000) }
        $startup = Join-Path $env:LOCALAPPDATA 'auto-pm/launcher/startup.log'
        if (Test-Path -LiteralPath $startup) { Copy-Item -LiteralPath $startup -Destination (Join-Path $Evidence "$stage-startup.log") }
        $launcher.Dispose()
    }
}

function Check-Visibility {
    foreach ($goals in @(@('A','Silver maple','Blue ocean','Copper garden'),
                          @('B','Blue ocean','Silver maple','Copper garden'),
                          @('New','Copper garden','Silver maple','Blue ocean'))) {
        $result = & $hostPython -I -B -X utf8 $observers visible $Evidence @goals
        if ($LASTEXITCODE -eq 3) { continue }
        if ($LASTEXITCODE -ne 0) { throw "Invalid or conflicting desktop evidence for $($goals[0])" }
        $result
    }
}

$savedEnvironment = @{}
foreach ($name in 'HOME','USERPROFILE','APPDATA','LOCALAPPDATA','PATH') {
    $savedEnvironment[$name] = [Environment]::GetEnvironmentVariable($name)
}
$originalAcl = Get-Acl -LiteralPath $Bundle
$isolation = $null
try {
    Assert-TraceReady
    & $hostPython -I -B -X utf8 $fixture prepare $scratch
    if ($LASTEXITCODE -ne 0) { throw 'Failed to prepare synthetic Git project' }
    $framework = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319'
    $references = @('UIAutomationClient.dll','UIAutomationTypes.dll','WindowsBase.dll') | ForEach-Object {
        '/reference:' + (Get-Item -LiteralPath (Join-Path $framework "WPF/$_")).FullName
    }
    $source = (Get-Item -LiteralPath (Join-Path $tests 'windows_trial_desktop.cs')).FullName
    & (Join-Path $framework 'csc.exe') /nologo /codepage:65001 /target:exe /platform:x64 "/out:$client" /reference:System.Drawing.dll @references $source
    if ($LASTEXITCODE -ne 0) { throw 'Failed to compile desktop UI Automation client' }

    $acl = Get-Acl -LiteralPath $Bundle
    $identity = [Security.Principal.WindowsIdentity]::GetCurrent().User
    $acl.AddAccessRule([Security.AccessControl.FileSystemAccessRule]::new($identity, 'Write', 'ContainerInherit,ObjectInherit', 'None', 'Deny'))
    Set-Acl -LiteralPath $Bundle -AclObject $acl
    $proofFile = Join-Path $Bundle 'write-access-probe'
    try { [IO.File]::WriteAllText($proofFile, '') } catch [UnauthorizedAccessException] {}
    if (Test-Path -LiteralPath $proofFile) { throw 'Installation directory is writable' }
    $report.readonly_install = $true

    $env:PATH = (Join-Path $Bundle 'git/cmd') + ';' + $env:PATH
    $probeIps = [ordered]@{}
    foreach ($site in 'api.github.com','www.python.org') {
        $ip = [Net.Dns]::GetHostAddresses($site) | Where-Object AddressFamily -eq InterNetwork | Select-Object -First 1
        if (-not $ip) { throw "Missing IPv4 calibration for $site" }
        $probeIps[$site] = $ip.IPAddressToString
    }
    Measure-AppNetwork online
    $order = & $hostPython -I -B -X utf8 (Join-Path $tests 'windows_network_order.py') online $bundledPython (Join-Path $scratch 'order')
    if ($LASTEXITCODE -ne 0) { throw 'Original synthetic order verification failed' }
    $report.order = ($order -join '' | ConvertFrom-Json)
    $a = Open-Trial A 'Silver maple' $false
    # Open-Trial requires normal exit and no surviving bundle process before returning.
    $report.filtered_images = @(Get-ChildItem -LiteralPath $Bundle -Recurse -File -Filter '*.exe' |
        Select-Object -ExpandProperty FullName)
    $isolation = Enable-TrialFirewall -Bundles @($Bundle)
    $blockedStart = Get-Date
    $report.offline = $isolation | Select-Object Group,Rules,Profiles,Executables,Probes,Control
    $report.phase = 'blocked'
    Measure-AppNetwork blocked
    $order = & $hostPython -I -B -X utf8 (Join-Path $tests 'windows_network_order.py') blocked $bundledPython (Join-Path $scratch 'order')
    if ($LASTEXITCODE -ne 0) { throw 'Original synthetic order verification failed' }
    if (($order -join '' | ConvertFrom-Json | ConvertTo-Json -Compress) -cne ($report.order | ConvertTo-Json -Compress)) { throw 'Original order identity changed' }
    if ((Open-Trial A 'Silver maple' $true) -ne $a) { throw 'Cold launch lost original request' }
    $project = Join-Path $scratch 'A/同名 工程'
    $packageGit = Join-Path $Bundle 'git/cmd/git.exe'
    if ($packageGit -notin $report.filtered_images -or $isolation.Controller.HasExited) {
        throw 'Bounded local Git read requires active filters on the exact executable'
    }
    $head = & $packageGit -C $project rev-parse --verify HEAD
    if ($LASTEXITCODE -ne 0 -or "$head" -notmatch '^[0-9a-f]{40}$') { throw 'Package Git could not read local HEAD' }
    $readme = & $packageGit -C $project show HEAD:README.md
    if ($LASTEXITCODE -ne 0 -or "$readme" -cne 'Synthetic existing project.') { throw 'Unexpected committed fixture' }
    $report.local_git = @{phase='blocked'; executable=$packageGit; head="$head"; readme="$readme"}
    Save-Report
    $proj = & $bundledPython -I -B -X utf8 -m auto_pm -w $project project list --json
    if ($LASTEXITCODE -ne 0) { throw 'Original project unavailable' }
    $pidValue = @(($proj -join "`n" | ConvertFrom-Json))[0].project_id
    if (-not $pidValue) { throw 'Original project ID missing' }
    $entry = & $bundledPython -I -B -X utf8 -m auto_pm -w $project pm inbox note --project-id $pidValue --title 'Local log' --original-words 'Offline synthetic local record'
    if ($LASTEXITCODE -ne 0) { throw 'Could not save offline local record' }
    $note = ($entry -join "`n" | ConvertFrom-Json).note.note_id
    $saved = & $bundledPython -I -B -X utf8 -m auto_pm -w $project pm inbox list --project-id $pidValue --notes-only
    if ($LASTEXITCODE -ne 0 -or -not $note -or ($saved -join "`n") -notmatch [regex]::Escape($note)) { throw 'Offline note readback failed' }
    $report.local_note_id = $note
    $gate = & $bundledPython -I -B -X utf8 -m auto_pm -w $project release ship HEAD --check-only --json
    $rc = $LASTEXITCODE
    $decision = $gate -join "`n" | ConvertFrom-Json
    $report.remote_check = @{exit=$rc; can_switch=$decision.can_switch; gate=$decision.gate.state}
    if ($rc -ne 2 -or $decision.can_switch -ne $false -or $decision.gate.state -ne 'missing') { throw 'Missing remote verdict did not stop check-only release' }
    & $hostPython -I -B -X utf8 $fixture share $scratch
    if ($LASTEXITCODE -ne 0) { throw 'Colleague failed to receive shared file' }
    $b = Open-Trial B 'Blue ocean' $false
    if (-not $a -or -not $b -or $a -eq $b) { throw 'Independent checkouts require distinct task IDs' }
    if ((Open-Trial A 'Silver maple' $true) -ne $a -or (Open-Trial B 'Blue ocean' $true) -ne $b) {
        throw 'Draft identity changed after reopening'
    }
    & $hostPython -I -B -X utf8 $fixture verify $scratch
    if ($LASTEXITCODE -ne 0) { throw 'Shared file or checkout isolation check failed' }
    $newId = Open-Trial New 'Copper garden' $false 'Greenhouse'
    $reopenedId = Open-Trial New 'Copper garden' $true 'Greenhouse'
    if (-not $newId -or $newId -ne $reopenedId -or $newId -in @($a, $b)) {
        throw 'New project did not retain its own draft after restart'
    }
    if ($isolation.Controller.HasExited) { throw 'Outbound isolation ended before desktop checks completed' }
    $report.shared_file = 'Shared drawing.md'
    Disable-TrialFirewall $isolation
    $isolation = $null
    $blockedEnd = Get-Date
    $report.phase = 'recovered'
    Measure-AppNetwork recovered
    $order = & $hostPython -I -B -X utf8 (Join-Path $tests 'windows_network_order.py') recovered $bundledPython (Join-Path $scratch 'order')
    if ($LASTEXITCODE -ne 0) { throw 'Original synthetic order verification failed' }
    if (($order -join '' | ConvertFrom-Json | ConvertTo-Json -Compress) -cne ($report.order | ConvertTo-Json -Compress)) { throw 'Original order identity changed' }
    if ((Open-Trial A 'Silver maple' $true) -ne $a) { throw 'Recovery changed the original request' }
    Read-AppDescendants $blockedStart $blockedEnd
    $report.process_trace_verified = $true
    foreach ($name in $savedEnvironment.Keys) { [Environment]::SetEnvironmentVariable($name,$savedEnvironment[$name]) }

    $visible = @(Check-Visibility)
    if ($visible.Count -ne 3) {
        Write-Host 'Reading the saved desktop screenshots using Windows OCR.'
        $winps = Join-Path $env:WINDIR 'System32/WindowsPowerShell/v1.0/powershell.exe'
        & $winps -NoProfile -NonInteractive -File (Join-Path $tests 'windows_trial_ocr.ps1') -Directory $Evidence
        $visible = @(Check-Visibility)
    }
    if ($visible.Count -ne 3) {
        $venv = Join-Path $scratch 'ocr-env'
        & $hostPython -I -m venv $venv
        if ($LASTEXITCODE -ne 0) { throw 'Fallback OCR environment creation failed' }
        $ocr = Join-Path $venv 'Scripts/python.exe'
        & $ocr -m pip install --disable-pip-version-check --quiet rapidocr-onnxruntime==1.4.4
        if ($LASTEXITCODE -ne 0) { throw 'Fallback OCR dependency unavailable' }
        & $ocr -I -B -X utf8 $observers ocr $Evidence
        if ($LASTEXITCODE -ne 0) { throw 'Fallback OCR failed' }
        $visible = @(Check-Visibility)
    }
    if ($visible.Count -ne 3) { throw 'Saved rows absent on reopened desktops' }
    $report.visible = @($visible[0], $visible[1])
    $report.created_project.visible = $visible[2]
    $report.utc_end = [datetime]::UtcNow.ToString('o')
    $report.verdict = 'PASS_SCOPED_GUI_DRAFT_AND_SEPARATE_CLI_ORDER'
    $report.passed = $true
} catch {
    $report.error = $_.Exception.Message
    throw
} finally {
    foreach ($name in $savedEnvironment.Keys) { [Environment]::SetEnvironmentVariable($name,$savedEnvironment[$name]) }
    try { Disable-TrialFirewall $isolation } finally {
        try { Set-Acl -LiteralPath $Bundle -AclObject $originalAcl } finally { Save-Report }
    }
}
