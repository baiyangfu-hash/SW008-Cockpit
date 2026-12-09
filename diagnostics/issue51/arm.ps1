param([ValidateSet('A','B')][string]$Arm)
$ErrorActionPreference = 'Stop'
$temp = (Get-Item -LiteralPath $env:RUNNER_TEMP).FullName
$evidenceRoot = (Get-Item -LiteralPath (Join-Path $temp 'evidence')).FullName
$evidence = [IO.Directory]::CreateDirectory((Join-Path $evidenceRoot $Arm)).FullName
$env:DIAG_EVIDENCE = $evidence
$env:DIAG_PATH_LOG = Join-Path $evidence 'paths.txt'
"arm=$Arm started; compiler not yet invoked" | Set-Content -LiteralPath $env:DIAG_PATH_LOG
trap { Add-Content -LiteralPath $env:DIAG_PATH_LOG -Value $_.Exception.Message; throw $_ }
. (Join-Path $PSScriptRoot 'native-paths.ps1')
$tests = Get-DiagnosticChildPath $temp "harness-$Arm"
$bundle = (Get-Item -LiteralPath (Join-Path $temp 'frozen/SW008-Cockpit-Trial')).FullName
$exe = Get-DiagnosticFile $bundle 'SW008-Cockpit-Trial.exe'
$hash = (Get-FileHash -LiteralPath $exe).Hash
if ($hash -cne (Get-Content -LiteralPath (Get-DiagnosticFile $evidenceRoot 'exe.sha256') -Raw).Trim()) { throw 'Frozen executable changed' }
$prepare = Get-DiagnosticFile $PSScriptRoot 'prepare.py'
$product = (Get-Item -LiteralPath (Join-Path $env:GITHUB_WORKSPACE 'product')).FullName
python -I $prepare $product $tests $Arm
if ($LASTEXITCODE -ne 0) { throw 'Cannot prepare fixed-candidate harness' }
$focused = Get-DiagnosticFile $tests 'focused.ps1'
& pwsh -NoProfile -File $focused -Bundle $bundle -Evidence $evidence 2>&1 |
    Tee-Object -FilePath (Join-Path $evidence 'driver.log')
exit $LASTEXITCODE
