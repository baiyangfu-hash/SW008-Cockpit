$ErrorActionPreference = 'Stop'
$temp = (Get-Item -LiteralPath $env:RUNNER_TEMP).FullName
$evidence = (Get-Item -LiteralPath (Join-Path $temp 'evidence')).FullName
$env:DIAG_PATH_LOG = Join-Path $evidence 'restore-paths.txt'
. (Join-Path $PSScriptRoot 'native-paths.ps1')

function Restore-Artifact([long]$Id, [string]$Name, [string]$Hash) {
    $url = "https://api.github.com/repos/baiyangfu-hash/SW008-Cockpit/actions/artifacts/$Id"
    $headers = @{Authorization="Bearer $env:GH_TOKEN"; Accept='application/vnd.github+json'}
    $record = Invoke-RestMethod $url -Headers $headers
    if ($record.expired -or $record.name -cne $Name -or $record.digest -cne "sha256:$Hash" -or
        $record.workflow_run.id -ne 48234140255 -or $record.workflow_run.head_sha -cne 'c1e23bc3f4c50679a364d2437398061ad91f88f7') { throw "Source mismatch for $Id" }
    $archive = Get-DiagnosticChildPath $temp "$Id.zip"
    Invoke-WebRequest "$url/zip" -Headers $headers -OutFile $archive
    if ((Get-FileHash -LiteralPath $archive).Hash -ine $Hash) { throw "Archive checksum mismatch for $Id" }
    $dest = Get-DiagnosticChildPath $temp "$Id"
    Expand-Archive -LiteralPath $archive -DestinationPath $dest
    return (Get-Item -LiteralPath $dest).FullName
}

$kit = Restore-Artifact 16252181425 'diagnostic-only-frozen-83f2b6c' '35639e95e085d6b8ed42e85c2735b082880b7d72e49800a0bd7379a7f6ca97a1'
$previous = Restore-Artifact 16252331307 'diagnostic-only-desktop-evidence' 'ce5741db3a005c1c5be9bb15aa518b01731147b39d32ae76d61e36ee6a542b89'
Remove-Item Env:GH_TOKEN
$zip = Get-DiagnosticFile $kit 'SW008-Cockpit-Windows-x64.zip'
$proof = Get-DiagnosticFile $previous 'provenance.json'
$provenance = Get-Content -LiteralPath $proof -Raw | ConvertFrom-Json
$zipHash = (Get-FileHash -LiteralPath $zip).Hash
if ($provenance.product_commit -cne $env:PRODUCT_COMMIT -or $provenance.packaging_commit -cne $env:PRODUCT_COMMIT -or
    $zipHash -ine $provenance.portable_zip_sha256) { throw 'Frozen product ZIP mismatch' }
$frozen = Get-DiagnosticChildPath $temp 'frozen'
python -I -m zipfile -e $zip $frozen
if ($LASTEXITCODE -ne 0) { throw 'Cannot extract frozen product ZIP' }
$exe = Get-DiagnosticFile (Join-Path $frozen 'SW008-Cockpit-Trial') 'SW008-Cockpit-Trial.exe'
$exeHash = (Get-FileHash -LiteralPath $exe).Hash
if ($exeHash -ine (Get-Content -LiteralPath (Get-DiagnosticFile $previous 'exe.sha256') -Raw).Trim()) { throw 'Executable checksum mismatch' }
Copy-Item -LiteralPath $proof -Destination $evidence
$exeHash | Set-Content -LiteralPath (Join-Path $evidence 'exe.sha256')
"sourceRun=48234140255 artifact=16252181425 zipSha256=$zipHash exeSha256=$exeHash" |
    Tee-Object -FilePath (Join-Path $evidence 'frozen.txt')
