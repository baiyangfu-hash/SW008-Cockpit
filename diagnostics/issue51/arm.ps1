param([ValidateSet('A','B')][string]$Arm)
$ErrorActionPreference = 'Stop'
$evidence = Join-Path $env:RUNNER_TEMP "evidence/$Arm"
$env:DIAG_EVIDENCE = $evidence
$tests = Join-Path $env:RUNNER_TEMP "harness-$Arm"
$null = New-Item -ItemType Directory -Path $evidence
$bundle = Join-Path $env:RUNNER_TEMP 'frozen/SW008-Cockpit-Trial'
$exe = Join-Path $bundle 'SW008-Cockpit-Trial.exe'
$hash = (Get-FileHash -LiteralPath $exe).Hash
if ($hash -cne (Get-Content "$env:RUNNER_TEMP/evidence/exe.sha256" -Raw).Trim()) { throw 'Frozen executable changed' }
python -I "$PSScriptRoot/prepare.py" "$env:GITHUB_WORKSPACE/product" $tests $Arm
if ($LASTEXITCODE -ne 0) { throw 'Cannot prepare fixed-candidate harness' }
& pwsh -NoProfile -File "$tests/focused.ps1" -Bundle $bundle -Evidence $evidence 2>&1 |
    Tee-Object -FilePath "$evidence/driver.log"
exit $LASTEXITCODE
