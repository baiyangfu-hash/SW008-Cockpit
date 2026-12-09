$ErrorActionPreference = 'Stop'
$temp = (Get-Item -LiteralPath $env:RUNNER_TEMP).FullName
$evidence = (Get-Item -LiteralPath (Join-Path $temp 'evidence')).FullName
$env:DIAG_PATH_LOG = Join-Path $evidence 'package-paths.txt'
'package started' | Set-Content -LiteralPath $env:DIAG_PATH_LOG
. (Join-Path $PSScriptRoot 'native-paths.ps1')
$repo = 'baiyangfu-hash/SW008-Cockpit'
$id = 16250253276
$expected = '579ceab0523b94c47f6380a04626d41f92373f1b9fda965d610d0b2b1cad117e'
$endpoint = "https://api.github.com/repos/$repo/actions/artifacts/$id"
$headers = @{Authorization="Bearer $env:GH_TOKEN"; Accept='application/vnd.github+json'}
$record = Invoke-RestMethod $endpoint -Headers $headers
if ($record.expired -or $record.workflow_run.head_sha -cne $env:PRODUCT_COMMIT -or $record.workflow_run.id -ne 48229875036 -or $record.digest -cne "sha256:$expected") { throw 'Unexpected source artifact' }
$archive = Get-DiagnosticChildPath $temp 'accepted.zip'
Invoke-WebRequest "$endpoint/zip" -Headers $headers -OutFile $archive
Remove-Item Env:GH_TOKEN
if ((Get-FileHash $archive).Hash -ne $expected) { throw 'Wheel artifact archive checksum mismatch' }
$accepted = Get-DiagnosticChildPath $temp 'accepted'
Expand-Archive -LiteralPath (Get-DiagnosticFile $temp 'accepted.zip') -DestinationPath $accepted
$product = (Get-Item -LiteralPath (Join-Path $env:GITHUB_WORKSPACE 'product')).FullName
Set-Location -LiteralPath $product
$package = Get-DiagnosticFile (Join-Path $product 'tests') 'windows_personal_package.ps1'
$kit = Get-DiagnosticChildPath $temp 'kit'
& $package -Accepted (Get-Item -LiteralPath $accepted).FullName -Output $kit -ProductCommit $env:PRODUCT_COMMIT 2>&1 |
    Tee-Object -FilePath (Join-Path $evidence 'packaging.log') | Out-Host
$zip = Get-DiagnosticFile $kit 'SW008-Cockpit-Windows-x64.zip'
$frozen = Get-DiagnosticChildPath $temp 'frozen'
python -I -m zipfile -e $zip $frozen
Add-Content -LiteralPath $env:DIAG_PATH_LOG -Value "extract exit=$LASTEXITCODE output=$frozen"
if ($LASTEXITCODE -ne 0) { throw 'Cannot extract frozen package' }
Copy-Item "$env:RUNNER_TEMP/kit/provenance.json","$env:RUNNER_TEMP/kit/SHA256SUMS.txt" $evidence
(Get-FileHash "$env:RUNNER_TEMP/frozen/SW008-Cockpit-Trial/SW008-Cockpit-Trial.exe").Hash | Set-Content "$evidence/exe.sha256"
@{wheel_source_run=48229875036; wheel_artifact_id=$id; wheel_artifact_sha256=$expected; diagnostic_commit=$env:GITHUB_SHA; runner_image=$env:ImageVersion} | ConvertTo-Json | Set-Content "$evidence/source.json"
