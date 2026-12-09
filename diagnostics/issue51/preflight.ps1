$ErrorActionPreference = 'Stop'
$evidence = [IO.Directory]::CreateDirectory("$env:RUNNER_TEMP/evidence/preflight").FullName
$exe = Join-Path $env:RUNNER_TEMP 'input-check.exe'
$compiler = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
& $compiler /nologo /target:exe /platform:x64 "/out:$exe" /reference:System.Drawing.dll /reference:System.Windows.Forms.dll "$PSScriptRoot/DesktopInput.cs" "$PSScriptRoot/Preflight.cs"
if ($LASTEXITCODE -ne 0) { throw 'Preflight failed to compile' }
whoami /groups | Select-String 'S-1-16-' | Set-Content "$evidence/integrity.txt"
$proc = Start-Process $exe -ArgumentList "driver `"$evidence`"" -PassThru -NoNewWindow -RedirectStandardOutput "$evidence/output.log" -RedirectStandardError "$evidence/error.log"
if (-not $proc.WaitForExit(45000)) { $proc.Kill($true); throw 'Input desktop check timed out' }
$proc.WaitForExit()
Get-Content "$evidence/output.log","$evidence/error.log"
if ($proc.ExitCode -ne 0) { throw 'Foreground input precondition failed' }
