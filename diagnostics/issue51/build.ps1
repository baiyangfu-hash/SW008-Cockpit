$ErrorActionPreference = 'Stop'
$repo = 'baiyangfu-hash/SW008-Cockpit'
$id = 16250253276
$expected = '579ceab0523b94c47f6380a04626d41f92373f1b9fda965d610d0b2b1cad117e'
$endpoint = "https://api.github.com/repos/$repo/actions/artifacts/$id"
$headers = @{Authorization="Bearer $env:GH_TOKEN"; Accept='application/vnd.github+json'}
$record = Invoke-RestMethod $endpoint -Headers $headers
if ($record.expired -or $record.workflow_run.head_sha -cne $env:PRODUCT_COMMIT -or $record.workflow_run.id -ne 48229875036 -or $record.digest -cne "sha256:$expected") { throw 'Unexpected source artifact' }
$archive = "$env:RUNNER_TEMP/accepted.zip"
Invoke-WebRequest "$endpoint/zip" -Headers $headers -OutFile $archive
Remove-Item Env:GH_TOKEN
if ((Get-FileHash $archive).Hash -ne $expected) { throw 'Wheel artifact archive checksum mismatch' }
Expand-Archive $archive "$env:RUNNER_TEMP/accepted"
Set-Location "$env:GITHUB_WORKSPACE/product"
./tests/windows_personal_package.ps1 -Accepted "$env:RUNNER_TEMP/accepted" -Output "$env:RUNNER_TEMP/kit" -ProductCommit $env:PRODUCT_COMMIT
$zip = "$env:RUNNER_TEMP/kit/SW008-Cockpit-Windows-x64.zip"
python -I -m zipfile -e $zip "$env:RUNNER_TEMP/frozen"
if ($LASTEXITCODE -ne 0) { throw 'Cannot extract frozen package' }
$evidence = "$env:RUNNER_TEMP/evidence"
Copy-Item "$env:RUNNER_TEMP/kit/provenance.json","$env:RUNNER_TEMP/kit/SHA256SUMS.txt" $evidence
(Get-FileHash "$env:RUNNER_TEMP/frozen/SW008-Cockpit-Trial/SW008-Cockpit-Trial.exe").Hash | Set-Content "$evidence/exe.sha256"
@{wheel_source_run=48229875036; wheel_artifact_id=$id; wheel_artifact_sha256=$expected; diagnostic_commit=$env:GITHUB_SHA; runner_image=$env:ImageVersion} | ConvertTo-Json | Set-Content "$evidence/source.json"
