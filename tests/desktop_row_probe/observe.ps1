$ErrorActionPreference = 'Stop'
$kit = Join-Path $env:RUNNER_TEMP 'kit'
$rows = [IO.Directory]::CreateDirectory("$env:RUNNER_TEMP/rows").FullName
$zip = Join-Path $kit 'SW008-Cockpit-Windows-x64.zip'
$meta = Get-Content -Raw -LiteralPath "$kit/provenance.json" | ConvertFrom-Json
if ($meta.product_commit -cne $env:PRODUCT_COMMIT -or $meta.packaging_commit -cne $env:PRODUCT_COMMIT -or
    $meta.packaging_run -ne $env:GITHUB_RUN_ID -or $meta.wheel_run -ne $env:GITHUB_RUN_ID -or
    (Get-FileHash $zip).Hash -ne $meta.portable_zip_sha256) { throw 'Archived package provenance mismatch' }
$target = Join-Path $env:RUNNER_TEMP 'archive'
python -I -m zipfile -e $zip $target
if ($LASTEXITCODE) { throw 'Package extraction failed' }
$bundle = Join-Path $target 'SW008-Cockpit-Trial'
$wheels = @(Get-ChildItem "$bundle/wheel/*.whl")
if ($wheels.Count -ne 1 -or (Get-FileHash $wheels[0].FullName).Hash -ne $meta.wheel_sha256) { throw 'Wheel mismatch' }
$exeHash = (Get-FileHash "$bundle/SW008-Cockpit-Trial.exe").Hash.ToLowerInvariant()
$previous = Get-Content -LiteralPath "$kit/acceptance/report.json" -Raw | ConvertFrom-Json
if (-not $previous.passed -or $previous.checks.Count -ne 4 -or @($previous.checks | Where-Object executable_sha256 -ne $exeHash).Count) {
    throw 'Executable differs from independently desktop-tested archive'
}
@{ head=$meta.product_commit; tree=(git rev-parse 'HEAD^{tree}'); run=$env:GITHUB_RUN_ID;
   exe_sha256=$exeHash; zip_sha256=$meta.portable_zip_sha256; wheel_sha256=$meta.wheel_sha256 } |
    ConvertTo-Json | Set-Content -Encoding utf8 "$rows/binding.json"
$fx = "$env:WINDIR/Microsoft.NET/Framework64/v4.0.30319"
$refs = @('UIAutomationClient','UIAutomationTypes','WindowsBase') | ForEach-Object { "/reference:$fx/WPF/$_.dll" }
$probe = Join-Path $env:RUNNER_TEMP 'RowProbe.exe'
$source = (Get-Item "$PSScriptRoot/RowProbe.cs").FullName
$desktop = (Get-Item "$PSScriptRoot/../windows_trial_desktop.cs").FullName
& "$fx/csc.exe" /nologo /codepage:65001 /main:RowProbe "/out:$probe" /reference:System.Drawing.dll /reference:System.Windows.Forms.dll /reference:System.Web.Extensions.dll @refs $source $desktop
if ($LASTEXITCODE) { throw 'Observer compilation failed' }
& "$PSScriptRoot/../windows_personal_desktop.ps1" -Bundle $bundle -Evidence $rows -RowProbe $probe
