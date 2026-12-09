$ErrorActionPreference = 'Stop'
$temp = (Get-Item -LiteralPath $env:RUNNER_TEMP).FullName
$evidence = [IO.Directory]::CreateDirectory((Join-Path $temp 'evidence/preflight')).FullName
$env:DIAG_PATH_LOG = Join-Path $evidence 'paths.txt'
"preflight started; compiler not yet invoked" | Set-Content -LiteralPath $env:DIAG_PATH_LOG
trap { Add-Content -LiteralPath $env:DIAG_PATH_LOG -Value $_.Exception.Message; throw $_ }
. (Join-Path $PSScriptRoot 'native-paths.ps1')
$compiler = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319/csc.exe'
$inputs = @('/nologo', '/target:exe', '/platform:x64', '/reference:System.Drawing.dll', '/reference:System.Windows.Forms.dll')
$inputs += Get-DiagnosticFile $PSScriptRoot 'DesktopInput.cs'
$inputs += Get-DiagnosticFile $PSScriptRoot 'Preflight.cs'
$exe = Invoke-DiagnosticCompiler $compiler $inputs (Get-DiagnosticChildPath $temp 'input-check.exe') $evidence
whoami /groups | Select-String 'S-1-16-' | Set-Content "$evidence/integrity.txt"
$proc = Start-Process $exe -ArgumentList "driver `"$evidence`"" -PassThru -NoNewWindow -RedirectStandardOutput "$evidence/output.log" -RedirectStandardError "$evidence/error.log"
if (-not $proc.WaitForExit(45000)) { $proc.Kill($true); throw 'Input desktop check timed out' }
$proc.WaitForExit()
Get-Content "$evidence/output.log","$evidence/error.log"
if ($proc.ExitCode -ne 0) { throw 'Foreground input precondition failed' }
