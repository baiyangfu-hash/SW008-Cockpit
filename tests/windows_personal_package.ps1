[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Accepted,
    [Parameter(Mandatory)][string]$Output,
    [Parameter(Mandatory)][string]$ProductCommit
)
$ErrorActionPreference = 'Stop'
$Accepted = (Get-Item -LiteralPath $Accepted).FullName
$out = [IO.Directory]::CreateDirectory($Output).FullName
$head = & git rev-parse HEAD
if ($LASTEXITCODE -ne 0 -or $head -cne $ProductCommit) { throw 'Packaging checkout does not match the verified wheel revision' }
$wheels = @(Get-ChildItem -LiteralPath "$Accepted/product-wheel" -Filter '*.whl')
if ($wheels.Count -ne 1) { throw 'Expected a single verified wheel' }
$wheel = $wheels[0]
$wheelHash = (Get-FileHash -LiteralPath $wheel.FullName).Hash.ToLowerInvariant()
$summaryFile = Join-Path $Accepted 'installed-product-report/summary.json'
$summary = Get-Content -LiteralPath $summaryFile -Raw | ConvertFrom-Json
if ($wheelHash -cne $summary.wheel_sha256 -or -not $summary.steps.Count -or @($summary.steps | Where-Object result -ne 'PASS').Count) {
    throw 'The supplied Windows wheel and its acceptance evidence do not match'
}
$root = Join-Path $env:RUNNER_TEMP 'portable-package'
./packaging/windows/build.ps1 -Wheel $wheel.FullName -Output $root
$bundle = Join-Path $root 'SW008-Cockpit-Trial'
$wheelDir = [IO.Directory]::CreateDirectory((Join-Path $bundle 'wheel')).FullName
Copy-Item -LiteralPath $wheel.FullName,'requirements/windows-py312.txt' -Destination $wheelDir
Copy-Item -LiteralPath 'packaging/windows/本机使用说明.md' -Destination $bundle
Copy-Item -LiteralPath 'packaging/windows/本机验收清单.md' -Destination $bundle
Copy-Item -LiteralPath 'auto_pm/contracts/agent-desk.md' -Destination (Join-Path $bundle 'Agent上班协议.md')
Copy-Item -LiteralPath 'packaging/windows/本机使用说明.md' -Destination $out
Copy-Item -LiteralPath $summaryFile -Destination (Join-Path $out 'wheel-acceptance.json')
Copy-Item -LiteralPath (Join-Path $Accepted 'installed-product-report/project-data-checks.xml') -Destination $out
Copy-Item -LiteralPath (Join-Path $Accepted 'installed-product-report/release-checks.xml') -Destination $out
Copy-Item -LiteralPath (Join-Path $Accepted 'installed-product-report/quality-outcomes.xml') -Destination $out
$qualityEvidence = [IO.Directory]::CreateDirectory((Join-Path $out 'mission-quality')).FullName
foreach ($name in 'manifest.json','failed.json','passed.json','run.json','checkpoint.json') {
    Copy-Item -LiteralPath (Join-Path $Accepted "installed-product-report/mission-quality/$name") -Destination $qualityEvidence
}
$buildInfo = Get-Content -LiteralPath (Join-Path $bundle 'build.json') -Raw | ConvertFrom-Json
$zip = Join-Path $out 'SW008-Cockpit-Windows-x64.zip'
& python -I -m zipfile -c $zip $bundle
if ($LASTEXITCODE -ne 0) { throw 'Packaging failed' }
$hash = (Get-FileHash -LiteralPath $zip).Hash.ToLowerInvariant()
@("$hash  SW008-Cockpit-Windows-x64.zip", "$wheelHash  SW008-Cockpit-Trial/wheel/$($wheel.Name)") |
    Set-Content -Encoding ascii -LiteralPath "$out/SHA256SUMS.txt"
[ordered]@{
    product_version=$buildInfo.product_version; product_commit=$ProductCommit; packaging_commit=$head; wheel_run=$env:GITHUB_RUN_ID; wheel_sha256=$wheelHash
    portable_zip_sha256=$hash; portable_zip_bytes=(Get-Item $zip).Length; packaging_run=$env:GITHUB_RUN_ID
} | ConvertTo-Json | Set-Content -Encoding utf8 -LiteralPath "$out/provenance.json"
