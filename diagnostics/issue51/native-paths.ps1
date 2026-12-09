# Resolve host-native paths before passing arguments to standalone Windows tools.
function Get-DiagnosticChildPath([string]$Directory, [string]$Leaf) {
    if ([IO.Path]::GetFileName($Leaf) -cne $Leaf -or $Leaf -in '.', '..', '') { throw "Expected a single filename: $Leaf" }
    $parent = Get-Item -LiteralPath $Directory -ErrorAction Stop
    if (-not $parent.PSIsContainer) { throw "Expected a directory: $Directory" }
    return (Join-Path -Path $parent.FullName -ChildPath $Leaf)
}

function Get-DiagnosticFile([string]$Directory, [string]$Leaf) {
    $path = Get-DiagnosticChildPath $Directory $Leaf
    Add-Content -LiteralPath $env:DIAG_PATH_LOG -Value "checking file=$path"
    $file = Get-Item -LiteralPath $path -ErrorAction Stop
    if ($file.PSIsContainer -or $file.DirectoryName -ine [IO.Path]::GetDirectoryName($path)) {
        throw "Unexpected file or parent: $path"
    }
    return $file.FullName
}

function Invoke-DiagnosticCompiler([string]$Compiler, [string[]]$CompilerArgs, [string]$Output, [string]$Evidence) {
    $actualCompiler = Get-DiagnosticFile ([IO.Path]::GetDirectoryName($Compiler)) ([IO.Path]::GetFileName($Compiler))
    $parent = (Get-Item -LiteralPath ([IO.Path]::GetDirectoryName($Output)) -ErrorAction Stop).FullName
    $leaf = [IO.Path]::GetFileName($Output)
    $target = Get-DiagnosticChildPath $parent $leaf
    Add-Content -LiteralPath $env:DIAG_PATH_LOG -Value (@("compiler=$actualCompiler", "output=$target") + $CompilerArgs)
    & $actualCompiler "/out:$target" @CompilerArgs 2>&1 | Tee-Object -FilePath (Join-Path $Evidence 'compiler.log') | Out-Host
    $code = $LASTEXITCODE
    Add-Content -LiteralPath $env:DIAG_PATH_LOG -Value "compilerExit=$code"
    if ($code -ne 0) { throw "Compilation failed with exit code $code" }
    return (Get-DiagnosticFile $parent $leaf)
}
