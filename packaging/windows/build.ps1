[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Wheel,
    [Parameter(Mandatory)][string]$Output
)
$ErrorActionPreference = 'Stop'
$wheelFile = Get-Item -LiteralPath $Wheel
if ($wheelFile.Name -notmatch '^auto_pm-[^-]+-py3-none-any\.whl$') {
    throw "Expected the accepted auto-pm wheel, got $($wheelFile.Name)"
}
$repo = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '../..')).Path
$outputDir = [IO.Directory]::CreateDirectory($Output).FullName
$bundle = Join-Path $outputDir 'SW008-Cockpit-Trial'
if (Test-Path -LiteralPath $bundle) { throw "Output already exists: $bundle" }
$runtime = [IO.Directory]::CreateDirectory((Join-Path $bundle 'runtime')).FullName

$base = & python -c 'import struct, sys; assert sys.version_info[:2] == (3, 12) and struct.calcsize("P") == 8; print(sys.base_prefix)'
if ($LASTEXITCODE -ne 0) { throw 'Build requires x64 CPython 3.12.' }
foreach ($part in 'pythonw.exe','python.exe','python312.dll','python3.dll','vcruntime140.dll','vcruntime140_1.dll','DLLs','LICENSE.txt') {
    Copy-Item -LiteralPath (Join-Path $base $part) -Destination $runtime -Recurse
}
$lib = [IO.Directory]::CreateDirectory((Join-Path $runtime 'Lib')).FullName
Get-ChildItem -LiteralPath (Join-Path $base 'Lib') -Force |
    Where-Object { $_.Name -notin 'site-packages','__pycache__','test' } |
    ForEach-Object { Copy-Item -LiteralPath $_.FullName -Destination $lib -Recurse }
$site = Join-Path $lib 'site-packages'
@('.', 'Lib', 'DLLs', 'Lib/site-packages', 'import site') |
    Set-Content -Encoding ascii -LiteralPath (Join-Path $runtime 'python312._pth')
& python -m pip --isolated install --disable-pip-version-check --no-compile --ignore-installed --only-binary=:all: --target $site --constraint (Join-Path $repo 'requirements/windows-py312.txt') $wheelFile.FullName
if ($LASTEXITCODE -ne 0) { throw "Wheel installation failed ($LASTEXITCODE)." }

# The installed product verifies its writable planning ledger against a real primary Git root.
$gitUrl = 'https://github.com/git-for-windows/git/releases/download/v2.56.1.windows.2/MinGit-2.56.1.2-64-bit.zip'
$gitSha = 'e9a9cad9be796c049d2bf709aadb728d85615011675b8e0c67548bda66f30d28'
$gitZip = Join-Path $outputDir 'MinGit-2.56.1.2-64-bit.zip'
Invoke-WebRequest -UseBasicParsing -Uri $gitUrl -OutFile $gitZip
if ((Get-FileHash -LiteralPath $gitZip -Algorithm SHA256).Hash -ne $gitSha) { throw 'MinGit checksum mismatch.' }
$gitRoot = [IO.Directory]::CreateDirectory((Join-Path $bundle 'git')).FullName
& tar.exe -xf $gitZip -C $gitRoot
if ($LASTEXITCODE -ne 0) { throw "MinGit extraction failed ($LASTEXITCODE)." }
& (Join-Path $gitRoot 'cmd/git.exe') --version
if ($LASTEXITCODE -ne 0) { throw 'Bundled Git failed its version check.' }

Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'trial_gui.py') -Destination $bundle
foreach ($name in 'trial_cli.py','repair_workspace_hooks.py','修复原工程Git钩子.cmd') {
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot $name) -Destination $bundle
}
Copy-Item -LiteralPath (Join-Path $repo 'LICENSE') -Destination $bundle
$compiler = [IO.Path]::Combine($env:WINDIR, 'Microsoft.NET', 'Framework64', 'v4.0.30319', 'csc.exe')
# Framework csc expects native Windows filenames; pass independently resolved, absolute paths.
$source = (Get-Item -LiteralPath (Join-Path $PSScriptRoot 'Launch.cs')).FullName
$exe = [IO.Path]::Combine($bundle, 'SW008-Cockpit-Trial.exe')
& $compiler /nologo /target:winexe /platform:x64 /optimize+ "/out:$exe" /reference:System.Windows.Forms.dll $source
if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $exe -PathType Leaf)) { throw "Launcher compilation failed ($LASTEXITCODE)." }
$version = & (Join-Path $runtime 'python.exe') -I -B -X utf8 -c 'import importlib.util, sys, auto_pm, PySide6, pytest, mypy; from importlib.metadata import version; assert importlib.util.find_spec("ruff") is not None; assert auto_pm.__version__ == version(auto_pm.__app_name__); print(sys.version.split()[0], auto_pm.__version__, PySide6.__version__)'
if ($LASTEXITCODE -ne 0) { throw 'Bundled Python failed its import check.' }
$packagingCommit = & git -C $repo rev-parse HEAD
if ($LASTEXITCODE -ne 0) { throw 'Cannot establish packaging revision.' }
@{
    wheel = $wheelFile.Name
    wheel_sha256 = (Get-FileHash -LiteralPath $wheelFile.FullName).Hash.ToLowerInvariant()
    packaging_commit = $packagingCommit
    product_version = $version.Split()[1]
    python_product_pyside_versions = $version
    mingit_url = $gitUrl
    mingit_sha256 = $gitSha
    architecture = 'x64'
    launcher_signature = [string](Get-AuthenticodeSignature -LiteralPath $exe).Status
} | ConvertTo-Json | Set-Content -Encoding utf8 -LiteralPath (Join-Path $bundle 'build.json')
