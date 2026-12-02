# Helpers for the hosted Windows acceptance job. No rules or verification tools
# are included in the delivered bundle.
function Get-TrialTcpResult {
    param([string]$Python, [string]$Address)
    $code = 'import socket,sys; s=socket.socket(); s.settimeout(4); print(s.connect_ex((sys.argv[1],443))); s.close()'
    $result = & $Python -I -B -c $code $Address
    if ($LASTEXITCODE -ne 0 -or "$result" -notmatch '^[0-9]+$') {
        throw "Could not measure TCP connectivity with $Python"
    }
    return [int]$result
}

function Start-TrialFilterProcess {
    param([string]$Directory, [string[]]$Programs)
    $source = Join-Path $PSScriptRoot 'windows_trial_firewall.cpp'
    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio/Installer/vswhere.exe'
    $vs = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
    if ($LASTEXITCODE -ne 0 -or -not $vs) { throw 'MSVC x64 tools unavailable for offline acceptance' }
    $toolchain = Join-Path $vs 'VC/Auxiliary/Build/vcvars64.bat'
    $helper = Join-Path $Directory 'trial-filter.exe'
    $manifest = Join-Path $Directory 'programs.txt'
    [IO.File]::WriteAllLines($manifest, $Programs, [Text.UTF8Encoding]::new($false))
    $build = Join-Path $Directory 'compile.cmd'
    @'
@echo off
call "%~1" >nul || exit /b 1
cl.exe /nologo /EHsc /std:c++17 /D_WIN32_WINNT=0x0A00 /Fe:trial-filter.exe "%~2" /link fwpuclnt.lib rpcrt4.lib
'@ | Set-Content -LiteralPath $build -Encoding ascii
    Push-Location -LiteralPath $Directory
    try {
        # Pass native arguments on the Windows command line; MSVC and SDK paths may contain spaces.
        $command = ('""{0}" "{1}" "{2}""' -f $build, $toolchain, $source)
        $compiler = [Diagnostics.ProcessStartInfo]::new($env:ComSpec, "/d /s /c $command")
        $compiler.UseShellExecute = $false
        $compiler.WorkingDirectory = $Directory
        $process = [Diagnostics.Process]::Start($compiler)
        try {
            if (-not $process.WaitForExit(90000)) { $process.Kill($true); throw 'Firewall test helper compiler timed out' }
            if ($process.ExitCode -ne 0) { throw "Firewall test helper failed to compile ($($process.ExitCode))" }
        } finally { $process.Dispose() }
    } finally { Pop-Location }

    $start = [Diagnostics.ProcessStartInfo]::new($helper)
    $start.Arguments = '"' + $manifest + '"'
    $start.WorkingDirectory = $Directory
    $start.UseShellExecute = $false
    $start.RedirectStandardInput = $true
    $start.RedirectStandardOutput = $true
    $start.RedirectStandardError = $true
    $controller = [Diagnostics.Process]::Start($start)
    try {
        $ready = $controller.StandardOutput.ReadLineAsync()
        if (-not $ready.Wait(45000)) { throw 'Activating outbound isolation timed out' }
        if ($ready.Result -cne "READY $($Programs.Count) $($Programs.Count * 2)") {
            if ($controller.HasExited) { throw "Activation failed: $($controller.StandardError.ReadToEnd())" }
            throw "Unexpected activation status: $($ready.Result)"
        }
        return $controller
    } catch {
        if (-not $controller.HasExited) { $controller.Kill() }
        $controller.WaitForExit()
        $controller.Dispose()
        throw
    }
}

function Disable-TrialFirewall {
    param($Isolation)
    if ($null -eq $Isolation) { return }
    if ($null -ne $Isolation.Controller) {
        $controller = $Isolation.Controller
        try {
            if ($controller.HasExited) { throw 'Trial outbound isolation ended before cleanup' }
            $controller.StandardInput.Close()
            if (-not $controller.WaitForExit(10000)) { $controller.Kill(); $controller.WaitForExit(); throw 'Timed out closing the trial filter session' }
            if ($controller.ExitCode -ne 0) { throw "Closing the trial filter session failed ($($controller.ExitCode))" }
        } finally {
            $controller.Dispose()
            $Isolation.Controller = $null
        }
    }
    if ($Isolation.Scratch -and (Test-Path -LiteralPath $Isolation.Scratch)) {
        Remove-Item -LiteralPath $Isolation.Scratch -Recurse -Force -ErrorAction Stop
    }
}
function Enable-TrialFirewall {
    param([Parameter(Mandatory)][string[]]$Bundles)
    # WFP applies these rules even when Windows Defender Firewall profiles have
    # been disabled on a runner image. No profile, adapter, or other app is modified.
    $programs = @($Bundles | ForEach-Object {
        $root = (Get-Item -LiteralPath $_ -ErrorAction Stop).FullName
        foreach ($required in 'SW008-Cockpit-Trial.exe','runtime/python.exe','runtime/pythonw.exe') {
            if (-not (Test-Path -LiteralPath (Join-Path $root $required) -PathType Leaf)) {
                throw "Bundled executable missing: $required"
            }
        }
        Get-ChildItem -LiteralPath $root -Recurse -File -Filter '*.exe' -ErrorAction Stop |
            ForEach-Object { $_.FullName }
    } | Sort-Object -Unique)
    $address = [Net.Dns]::GetHostAddresses('api.github.com') |
        Where-Object AddressFamily -eq InterNetwork | Select-Object -First 1
    if ($null -eq $address) { throw 'Could not resolve the GitHub HTTPS control endpoint' }
    $ip = $address.IPAddressToString
    $hostPython = (Get-Command python.exe -CommandType Application -ErrorAction Stop | Select-Object -First 1).Source
    $interpreters = @($Bundles | ForEach-Object { Join-Path $_ 'runtime/python.exe' })
    foreach ($python in $interpreters) {
        if ((Get-TrialTcpResult $python $ip) -ne 0) { throw 'The calibration endpoint must be reachable before applying bundle isolation' }
    }

    $scratch = Join-Path ([IO.Path]::GetTempPath()) ("sw008-test-wfp-" + [guid]::NewGuid().ToString('N'))
    $null = New-Item -ItemType Directory -Path $scratch -ErrorAction Stop
    $isolation = [pscustomobject]@{
        Group = 'dynamic WFP session'; Rules = $programs.Count * 2
        Profiles = 'ALE_AUTH_CONNECT_V4 + ALE_AUTH_CONNECT_V6'; Executables = $programs.Count
        Probes = @(); Control = 'api.github.com TCP/443'; Controller = $null; Scratch = $scratch
    }
    try {
        $isolation.Controller = Start-TrialFilterProcess $scratch $programs
        foreach ($python in $interpreters) {
            $blocked = Get-TrialTcpResult $python $ip
            if ($blocked -notin @(10013, 10060, 10051, 10065)) {
                throw "Bundled Python did not demonstrate blocked outbound TCP: $blocked"
            }
            $isolation.Probes += [pscustomobject]@{ program=$python; before=0; during=$blocked }
        }
        if ((Get-TrialTcpResult $hostPython $ip) -ne 0) { throw 'Independent online control failed during the blocked probes' }
        return $isolation
    } catch {
        Disable-TrialFirewall $isolation
        throw
    }
}

function Assert-TrialStopped {
    param([Parameter(Mandatory)][string]$Bundle)
    $resolved = (Get-Item -LiteralPath $Bundle -ErrorAction Stop).FullName.TrimEnd('\') + '\'
    $limit = [DateTime]::UtcNow.AddSeconds(8)
    $quiet = $null
    do {
        $found = @(Get-CimInstance Win32_Process -ErrorAction Stop | Where-Object {
            $_.ExecutablePath -and $_.ExecutablePath.StartsWith($resolved, [StringComparison]::OrdinalIgnoreCase)
        })
        if ($found.Count -eq 0) {
            if ($null -eq $quiet) { $quiet = [DateTime]::UtcNow }
            $observed = ([DateTime]::UtcNow - $quiet).TotalMilliseconds
            if ($observed -ge 1250) {
                return [pscustomobject]@{ bundle=$Bundle; remaining=0; continuous_quiet_ms=[int]$observed }
            }
        } else { $quiet = $null }
        Start-Sleep -Milliseconds 200
    } while ([DateTime]::UtcNow -lt $limit)
    $details = ($found | ForEach-Object { "$($_.Name) ($($_.ProcessId))" }) -join ', '
    throw "Bundle processes survived normal close: $details"
}
