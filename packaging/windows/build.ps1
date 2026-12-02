param([Parameter(Mandatory)][string]$Output)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path "$PSScriptRoot/../..").Path
$package = Join-Path $Output 'SW008-Cockpit-Trial'
$runtime = Join-Path $package 'runtime'
if (Test-Path -LiteralPath $package) { throw 'Refusing to overwrite an existing trial directory' }
$null = New-Item -ItemType Directory -Path $runtime
$base = python -c 'import sys; print(sys.base_prefix)'
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
foreach ($part in 'pythonw.exe','python.exe','python312.dll','python3.dll','vcruntime140.dll','vcruntime140_1.dll','Lib','DLLs') {
    $item = Join-Path $base $part
    if (Test-Path -LiteralPath $item) { Copy-Item -LiteralPath $item -Destination $runtime -Recurse }
}
if (-not (Test-Path "$runtime/python312.dll")) { throw 'Expected an x64 Python 3.12 distribution' }
$site = Join-Path $runtime 'Lib/site-packages'
if (Test-Path $site) { Remove-Item -LiteralPath $site -Recurse -Force }
# The private interpreter cannot inherit host site-packages, the registry or user Python settings.
@('.','Lib','DLLs','Lib/site-packages') | Set-Content -Encoding ascii -LiteralPath "$runtime/python312._pth"
python -m build --wheel --outdir "$Output/wheel" $repo
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$wheel = @(Get-ChildItem -LiteralPath "$Output/wheel" -Filter '*.whl')
if ($wheel.Count -ne 1) { throw 'Expected exactly one trial wheel' }
python -m pip install --disable-pip-version-check --no-compile --target $site --constraint "$repo/requirements/windows-py312.txt" $wheel[0].FullName
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Copy-Item -LiteralPath "$PSScriptRoot/trial_gui.py" -Destination $package
Copy-Item -LiteralPath "$repo/LICENSE" -Destination $package
$compiler = "$env:WINDIR/Microsoft.NET/Framework64/v4.0.30319/csc.exe"
& $compiler /nologo /target:winexe /platform:x64 /optimize+ "/out:$package/SW008-Cockpit-Trial.exe" /reference:System.Windows.Forms.dll "$PSScriptRoot/Launch.cs"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
@"
SW008 驾驶舱 Windows x64 试用版
1. 解压整个文件夹，再双击 SW008-Cockpit-Trial.exe。
2. 默认只打开独立的示例工程。请勿把正式项目或凭据复制进试用目录。
3. 正常关窗停止本地刷新。此版不会自动更新，也不需要管理员权限。
4. 要保留试用记录，保留 TrialData 文件夹。不需要试用时，可删除整个试用目录。
"@ | Set-Content -Encoding utf8 -LiteralPath "$package/先读我.txt"
$commit = git -C $repo rev-parse HEAD
$version = python --version
@{commit=$commit;python=$version;architecture='x64';signature=[string](Get-AuthenticodeSignature -LiteralPath "$package/SW008-Cockpit-Trial.exe").Status} |
    ConvertTo-Json | Set-Content -Encoding utf8 -LiteralPath "$package/build.json"
