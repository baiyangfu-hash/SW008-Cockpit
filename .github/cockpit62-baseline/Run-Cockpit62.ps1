[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Receipt
)

Set-StrictMode -Version 3.0
$ErrorActionPreference = 'Stop'
$expectedSha = '7972d8fcc11ff36050b077a7bc20326578b1db4d44db0cc3a339f4f1d3002e37'
$baseline = '19c6b2e7044a15b9d586b01f758740e403f458ec'
$report = [ordered]@{
    schema_version = 'cockpit62-windows-baseline.v2'
    passed = $false
    stage = 'prerequisites'
    desktop_replay_attempted = $false
    exe_start_intent = $false
    archive_verified = $false
    baseline = 'v1.3.5'
    baseline_commit = $baseline
    expected_zip_sha256 = $expectedSha
    stages = [ordered]@{}
    cleanup = [ordered]@{
        clipboard = 'copy_not_started'
        clipboard_capture_removed = $null
        temporary_directory_removed = $null
    }
}
$scratch = $null
$launcher = $null
$gui = $null
$clean = $true
$receiptPath = $null
$originalEnvironment = @{}

function Invoke-Stage([string]$Phase, [string]$Executable, [string[]]$Arguments, [int]$Seconds) {
    $entry = [ordered]@{ exit_code = $null; result = 'start_failed' }
    $report.stages[$Phase] = $entry
    $start = [Diagnostics.ProcessStartInfo]::new($Executable)
    $start.UseShellExecute = $false
    $start.CreateNoWindow = $true
    $start.WorkingDirectory = $scratch
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $start.StandardOutputEncoding = [Text.Encoding]::UTF8
    $start.StandardErrorEncoding = [Text.Encoding]::UTF8
    $start.Arguments = ($Arguments | ForEach-Object {
        if ($_ -match '["\x00-\x1f]') { throw 'Unsupported character in fixture tool argument.' }
        '"' + $_ + '"'
    }) -join ' '
    $child = [Diagnostics.Process]::Start($start)
    try {
        $entry.result = 'running'
        $stdout = $child.StandardOutput.ReadToEndAsync()
        $stderr = $child.StandardError.ReadToEndAsync()
        if (-not $child.WaitForExit($Seconds * 1000)) {
            $child.Kill()
            $null = $child.WaitForExit(5000)
            $entry.result = 'timeout'
            if ($child.HasExited) { $entry.exit_code = $child.ExitCode }
            throw 'Fixture subprocess timed out.'
        }
        $entry.exit_code = $child.ExitCode
        if (-not [Threading.Tasks.Task]::WaitAll([Threading.Tasks.Task[]]@($stdout, $stderr), 5000)) {
            $entry.result = 'output_not_closed'
            throw 'Fixture subprocess output did not close.'
        }
        if ($Phase -eq 'native_clipboard' -and $stdout.Result.Trim() -ceq 'clipboard_cleared_and_empty') {
            $report.cleanup.clipboard = 'owned_copy_cleared_and_empty_verified'
        }
        if ($child.ExitCode -ne 0) {
            $entry.result = 'subprocess_failed'
            if ($Phase -in @('native_clipboard', 'native_preflight')) {
                switch ($child.ExitCode) {
                    10 { $entry.result = 'clipboard_nonempty_untouched' }
                    11 { $entry.result = 'clipboard_ownership_or_content_unverified' }
                    12 { $entry.result = 'clipboard_cleanup_unverified' }
                    13 { $entry.result = 'desktop_or_clipboard_unavailable' }
                }
                if ($child.ExitCode -eq 10) {
                    $report.cleanup.clipboard = 'nonempty_untouched'
                }
            }
            throw 'Fixture subprocess reported a failed check.'
        }
        $entry.result = 'completed'
        return $stdout.Result
    } finally {
        $child.Dispose()
    }
}

function Get-PackagedChildren {
    Get-CimInstance Win32_Process -Filter "ParentProcessId=$($launcher.Id)" |
        Where-Object { $_.Name -eq 'pythonw.exe' -and $_.ExecutablePath -eq $nativePython }
}

function Wait-PackagedWindow([string[]]$Titles) {
    $timer = [Diagnostics.Stopwatch]::StartNew()
    do {
        if ($launcher.HasExited) { throw "Packaged launcher exited early ($($launcher.ExitCode))." }
        $visible = Get-PackagedChildren |
            ForEach-Object { Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue } |
            Where-Object { $_.MainWindowHandle -ne 0 -and $Titles -contains $_.MainWindowTitle } |
            Select-Object -First 1
        if ($visible) { return $visible }
        Start-Sleep -Milliseconds 250
    } while ($timer.Elapsed.TotalSeconds -lt 55)
    throw 'Expected native window did not appear in the packaged process.'
}

function Write-Receipt {
    if (-not $receiptPath) { return }
    $pending = $receiptPath + '.pending'
    $json = $report | ConvertTo-Json -Depth 12 -Compress
    [IO.File]::WriteAllText($pending, $json, [Text.UTF8Encoding]::new($false))
    if ([IO.File]::Exists($receiptPath)) {
        [IO.File]::Replace($pending, $receiptPath, [System.Management.Automation.Language.NullString]::Value)
    } else { [IO.File]::Move($pending, $receiptPath) }
}

try {
    if ($Receipt) {
        $candidate = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($Receipt)
        if ((Test-Path -LiteralPath $candidate) -or -not [IO.Directory]::Exists([IO.Path]::GetDirectoryName($candidate))) {
            throw 'Receipt must be a new file in an existing directory.'
        }
        $receiptPath = $candidate
    }
    if ($env:OS -ne 'Windows_NT' -or -not [Environment]::Is64BitProcess -or
        -not [Environment]::UserInteractive -or [Diagnostics.Process]::GetCurrentProcess().SessionId -eq 0) {
        throw 'Use 64-bit Windows PowerShell in an existing interactive disposable Windows desktop.'
    }
    if ($PSVersionTable.PSEdition -ne 'Desktop' -or $PSVersionTable.PSVersion.Major -ne 5 -or
        $PSVersionTable.PSVersion.Minor -ne 1) { throw 'Use Windows PowerShell 5.1.' }
    $report.stages['powershell_5_1_x64'] = @{ result = 'confirmed' }
    $report.stage = 'cim_preflight'
    $cim = Get-CimInstance Win32_Process -Filter "ProcessId=$PID"
    if (-not $cim -or -not $cim.ExecutablePath) { throw 'Win32_Process CIM process lookup is required.' }
    $report.stages['cim_preflight'] = @{ result = 'confirmed' }
    $report.stage = 'framework64_wpf_preflight'
    $framework = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319'
    $references = @('UIAutomationClient.dll', 'UIAutomationTypes.dll', 'WindowsBase.dll') |
        ForEach-Object { '/reference:' + (Get-Item -LiteralPath (Join-Path $framework "WPF\$_")).FullName }
    $compiler = (Get-Item -LiteralPath (Join-Path $framework 'csc.exe')).FullName
    $scratch = [IO.Directory]::CreateDirectory(
        (Join-Path ([IO.Path]::GetTempPath()) ('cockpit62-' + [guid]::NewGuid().ToString('N')))
    ).FullName

    $report.stages['framework64_wpf_preflight'] = @{ result = 'confirmed' }
    $report.stage = 'compile_desktop_driver'
    $driver = Join-Path $scratch 'DesktopProbe.exe'
    $source = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'DesktopProbe.cs')).FullName
    $compileArgs = @('/nologo', '/platform:x64', '/target:exe', '/codepage:65001',
                     "/out:$driver") + $references + @($source)
    $null = Invoke-Stage 'compile_desktop_driver' $compiler $compileArgs 60
    if (-not (Test-Path -LiteralPath $driver -PathType Leaf)) { throw 'Desktop driver unavailable.' }
    $report.stage = 'native_preflight'
    $null = Invoke-Stage 'native_preflight' $driver @('preflight') 20
    $report.cleanup.clipboard = 'initially_empty'
    Write-Receipt

    $report.stage = 'archive_verification'
    $stagedZip = Join-Path $scratch 'official-v1.3.5.zip'
    $zipUrl = 'https://github.com/baiyangfu-hash/SW008-Cockpit/releases/download/v1.3.5/SW008-Cockpit-Windows-x64.zip'
    $curl = (Get-Command curl.exe -CommandType Application).Source
    $null = Invoke-Stage 'official_zip_download' $curl @(
        '--disable', '--fail', '--silent', '--show-error', '--location', '--proto', '=https',
        '--proto-redir', '=https', '--max-time', '175', '--output', $stagedZip, $zipUrl
    ) 180
    $actualSha = (Get-FileHash -LiteralPath $stagedZip -Algorithm SHA256).Hash.ToLowerInvariant()
    $report['observed_zip_sha256'] = $actualSha
    if ($actualSha -cne $expectedSha) { throw 'Pinned v1.3.5 ZIP SHA-256 mismatch.' }
    $report.archive_verified = $true
    $unzipped = Join-Path $scratch 'extracted'
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($stagedZip, $unzipped)
    Remove-Item -LiteralPath $stagedZip
    $exe = @(Get-ChildItem -LiteralPath $unzipped -Filter 'SW008-Cockpit-Trial.exe' -Recurse -File)
    if ($exe.Count -ne 1) { throw 'Expected exactly one packaged cockpit launcher.' }
    $bundle = $exe[0].Directory.FullName
    $report['executable_sha256'] = (Get-FileHash -LiteralPath $exe[0].FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    $nativePython = (Get-Item -LiteralPath (Join-Path $bundle 'runtime\pythonw.exe')).FullName
    $python = (Get-Item -LiteralPath (Join-Path $bundle 'runtime\python.exe')).FullName
    $git = (Get-Item -LiteralPath (Join-Path $bundle 'git\cmd\git.exe')).FullName

    $report.stage = 'bundled_runtime_preflight'
    $null = Invoke-Stage 'bundled_python' $python @('-I', '-B', '-c',
        'import sys; raise SystemExit(int(sys.version_info[:2] != (3, 12) or sys.maxsize <= 2**32))') 30
    $null = Invoke-Stage 'bundled_git' $git @('--version') 30

    $report.stage = 'prepare_fixture'
    foreach ($name in 'HOME', 'USERPROFILE', 'LOCALAPPDATA', 'APPDATA', 'TEMP', 'TMP', 'PATH') {
        $originalEnvironment[$name] = [Environment]::GetEnvironmentVariable($name)
    }
    $profileA = [IO.Directory]::CreateDirectory((Join-Path $scratch 'profile-a')).FullName
    $env:HOME = $profileA
    $env:USERPROFILE = $profileA
    $env:LOCALAPPDATA = [IO.Directory]::CreateDirectory((Join-Path $profileA 'Local')).FullName
    $env:APPDATA = [IO.Directory]::CreateDirectory((Join-Path $profileA 'Roaming')).FullName
    $env:TEMP = [IO.Directory]::CreateDirectory((Join-Path $scratch 'process-temp')).FullName
    $env:TMP = $env:TEMP
    $env:PATH = [IO.Path]::GetDirectoryName($git) + ';' + $env:PATH
    $null = [IO.Directory]::CreateDirectory((Join-Path $scratch 'profile-b0\Local'))
    $null = [IO.Directory]::CreateDirectory((Join-Path $scratch 'profile-b1\Local'))
    $project = Join-Path $scratch 'Engineering sample A'
    $probe = Join-Path $PSScriptRoot 'probe.py'
    $probeArgs = @('-I', '-B', '-X', 'utf8', $probe)
    $null = Invoke-Stage 'prepare_fixture' $python ($probeArgs + @('prepare', $scratch, $bundle)) 150

    $report.stage = 'select_existing_registration'
    $launchInfo = [Diagnostics.ProcessStartInfo]::new($exe[0].FullName)
    $launchInfo.UseShellExecute = $true
    $launchInfo.Verb = 'open'
    $launchInfo.WorkingDirectory = $scratch
    $report.exe_start_intent = $true
    Write-Receipt
    $launcher = [Diagnostics.Process]::Start($launchInfo)
    if (-not $launcher) { throw 'The packaged EXE did not start.' }
    $report.desktop_replay_attempted = $true
    Write-Receipt
    $null = $launcher.Handle
    $picker = Wait-PackagedWindow @('工程中心')
    $null = Invoke-Stage 'switch_registration' $driver @([string]$picker.Id, 'switch', $project) 35
    $gui = Wait-PackagedWindow @('我的驾驶舱')
    $null = $gui.Handle
    $report['argv_source'] = 'Pinned packaged EXE / native project center clipboard'

    $report.stage = 'snapshot'
    $null = Invoke-Stage 'snapshot' $python ($probeArgs + @('snapshot', $scratch, $bundle)) 60
    $report.stage = 'native_clipboard'
    $report.cleanup.clipboard = 'pending'
    try {
        $null = Invoke-Stage 'native_clipboard' $driver @([string]$gui.Id, 'copy-onboard', (Join-Path $scratch 'clipboard.txt')) 50
        $report.stage = 'copy_snapshot'
    } finally {
        $null = Invoke-Stage 'copy_snapshot' $python ($probeArgs + @('copy_snapshot', $scratch, $bundle)) 60
    }
    $report.stage = 'isolated_profile_replay'
    $null = Invoke-Stage 'isolated_profile_replay' $python ($probeArgs + @('verify', $scratch, $bundle)) 330

    $report.stage = 'close_packaged_exe'
    if (-not $gui.CloseMainWindow() -or -not $launcher.WaitForExit(15000) -or
        $launcher.ExitCode -ne 0 -or -not $gui.WaitForExit(1500)) {
        throw 'The packaged cockpit did not close normally.'
    }
    $report.stages['close_packaged_exe'] = @{ exit_code = $launcher.ExitCode; result = 'completed' }
    $report.passed = $true
    $report.stage = 'complete'
} catch {
} finally {
    if ($launcher -and -not $launcher.HasExited) {
        try {
            Get-PackagedChildren | ForEach-Object {
                $packagedChild = Get-Process -Id $_.ProcessId -ErrorAction SilentlyContinue
                if ($packagedChild) {
                    try {
                        if (-not $packagedChild.HasExited -and $packagedChild.Path -eq $nativePython) {
                            $packagedChild.Kill()
                            if (-not $packagedChild.WaitForExit(5000)) {
                                throw 'Packaged GUI child is still running.'
                            }
                        }
                    } finally { $packagedChild.Dispose() }
                }
            }
            if (-not $launcher.WaitForExit(1500)) { $launcher.Kill() }
            if (-not $launcher.WaitForExit(5000)) { throw 'Launcher is still running.' }
        } catch {
            $clean = $false
            $report['cleanup_error'] = 'Could not stop the fixture launcher and verified children.'
        }
    }
    if ($gui) {
        try {
            if (-not $gui.HasExited) {
                $gui.Kill()
                if (-not $gui.WaitForExit(5000)) { throw 'Packaged GUI is still running.' }
            }
        } catch {
            $clean = $false
            $report['cleanup_error'] = 'Could not stop the verified packaged GUI process.'
        } finally { $gui.Dispose() }
    }
    foreach ($name in $originalEnvironment.Keys) {
        [Environment]::SetEnvironmentVariable($name, $originalEnvironment[$name])
    }
    if ($scratch) {
        try {
            $evidencePath = Join-Path $scratch 'evidence.json'
            if (Test-Path -LiteralPath $evidencePath) {
                $report['evidence'] = Get-Content -Raw -LiteralPath $evidencePath -Encoding UTF8 | ConvertFrom-Json
            }
            if ($launcher -and $launcher.HasExited) {
                $report['launcher_exit_code'] = $launcher.ExitCode
            }
        } catch {
            $clean = $false
            $report['cleanup_error'] = 'Could not read the sanitized evidence or launcher status.'
        }
        try {
            $clipboardPath = Join-Path $scratch 'clipboard.txt'
            if (Test-Path -LiteralPath $clipboardPath) { Remove-Item -LiteralPath $clipboardPath -Force }
            $report.cleanup.clipboard_capture_removed = -not (Test-Path -LiteralPath $clipboardPath)
            if ($clean) { Remove-Item -LiteralPath $scratch -Recurse -Force }
            $report.cleanup.temporary_directory_removed = -not (Test-Path -LiteralPath $scratch)
        } catch {
            $clean = $false
            $report['cleanup_error'] = 'Disposable fixture or temporary clipboard cleanup could not be verified.'
        }
    }
    if ($launcher) { $launcher.Dispose() }
    if (-not $clean) {
        $report.passed = $false
        if ($report.stage -eq 'complete') { $report.stage = 'cleanup' }
    }
}
Write-Receipt
if (-not $report.passed) { exit 1 }
