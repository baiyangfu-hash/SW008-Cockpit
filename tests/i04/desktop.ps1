param([Parameter(Mandatory)][string]$Bundle,[Parameter(Mandatory)][string]$Evidence)
$ErrorActionPreference = 'Stop'
$tests = Split-Path $PSScriptRoot -Parent
$scratch = [IO.Directory]::CreateDirectory((Join-Path $env:RUNNER_TEMP 'i04-desktop')).FullName
$Evidence = [IO.Directory]::CreateDirectory($Evidence).FullName
$hostPython = (Get-Command python.exe -CommandType Application | Select-Object -First 1).Source
$bundledPython = Join-Path $Bundle 'runtime/python.exe'
$env:PATH = (Join-Path $Bundle 'git/cmd') + ';' + $env:PATH
$client = Join-Path $scratch 'desktop.exe'
$exe = Join-Path $Bundle 'SW008-Cockpit-Trial.exe'
$rows = @()
function Run-Checked($Binary, [array]$Argv) {
    & $Binary @Argv
    if ($LASTEXITCODE -ne 0) { throw "Native command failed ($LASTEXITCODE): $Binary $($Argv[0])" }
}
# Reuse the unchanged native window lookup and installed CLI draft reader.
$tokens = $null
$errorsFound = $null
$ast = [Management.Automation.Language.Parser]::ParseFile((Join-Path $tests 'windows_personal_desktop.ps1'),[ref]$tokens,[ref]$errorsFound)
if ($errorsFound.Count) { throw 'Invalid desktop test source' }
foreach ($name in 'Wait-Window','Read-Drafts') {
    $fn = $ast.Find({param($node) $node -is [Management.Automation.Language.FunctionDefinitionAst] -and $node.Name -ceq $name},$false)
    . ([ScriptBlock]::Create($fn.Extent.Text))
}
$framework = Join-Path $env:WINDIR 'Microsoft.NET/Framework64/v4.0.30319'
$refs = @('UIAutomationClient.dll','UIAutomationTypes.dll','WindowsBase.dll') | ForEach-Object { '/reference:' + (Join-Path "$framework/WPF" $_) }
Run-Checked (Join-Path $framework 'csc.exe') (@('/nologo','/codepage:65001','/target:exe','/platform:x64',"/out:$client",'/reference:System.Drawing.dll') + $refs + @((Join-Path $tests 'windows_trial_desktop.cs')))
$fixture = Join-Path $tests 'windows_personal_fixtures.py'
Run-Checked $hostPython @('-I','-B',$fixture,'prepare',$scratch)
Run-Checked $hostPython @('-I','-B',$fixture,'share',$scratch)
foreach ($stage in 'first-B','first-A','reopen-A') {
    $tag = $stage.Split('-')[1]
    $root = Join-Path $scratch "$tag/同名 工程"
    $goal = if ($tag -eq 'A') { 'Silver maple' } else { 'Blue ocean' }
    $profile = Join-Path $scratch "profile-$tag"
    $env:HOME = $env:USERPROFILE = [IO.Directory]::CreateDirectory($profile).FullName
    $env:LOCALAPPDATA = [IO.Directory]::CreateDirectory((Join-Path $profile 'AppData/Local')).FullName
    $env:APPDATA = [IO.Directory]::CreateDirectory((Join-Path $profile 'AppData/Roaming')).FullName
    $start = [Diagnostics.ProcessStartInfo]::new($exe)
    $start.UseShellExecute = $true
    $start.Verb = 'open'
    $start.WorkingDirectory = $scratch
    $launcher = [Diagnostics.Process]::Start($start)
    $gui = $null
    try {
        if ($stage.StartsWith('first')) {
            $picker = Wait-Window $launcher '选择工程'
            Run-Checked $client @($picker.Id,'open-project',$root)
        }
        $gui = Wait-Window $launcher '我的驾驶舱'
        if ($stage.StartsWith('first')) {
            $null = Read-Drafts $root ''
            Run-Checked $client @($gui.Id,'save',$goal)
            Start-Sleep -Milliseconds 800
        } else {
            Start-Sleep -Seconds 6
            Run-Checked $client @($gui.Id,'capture',(Join-Path $Evidence $stage))
        }
        $requestId = Read-Drafts $root $goal
        $rows += [ordered]@{stage=$stage;root=$root;request=$requestId;goal=$goal;gui=$gui.Id;exe_sha256=(Get-FileHash $exe).Hash}
        ConvertTo-Json -InputObject $rows -Depth 4 | Set-Content (Join-Path $Evidence 'desktop.json')
        if ($stage -eq 'first-A') {
            Run-Checked $hostPython @('-B','-X','utf8',(Join-Path $PSScriptRoot 'personal.py'),$scratch,$Bundle,(Join-Path $Evidence 'personal.json'),$requestId,$rows[0].request)
        }
        if ($stage -eq 'reopen-A') {
            if ($requestId -cne $rows[1].request) { throw 'Reopened different request' }
            Run-Checked (Join-Path $env:WINDIR 'System32/WindowsPowerShell/v1.0/powershell.exe') @('-NoProfile','-NonInteractive','-File',(Join-Path $tests 'windows_trial_ocr.ps1'),'-Directory',$Evidence)
            Run-Checked $hostPython @('-I','-B','-X','utf8',(Join-Path $tests 'windows_trial_observations.py'),'visible',$Evidence,'A',$goal,'Blue ocean')
        }
    } finally {
        if ($gui -and !$gui.HasExited) { $null = $gui.CloseMainWindow() }
        if (!$launcher.WaitForExit(15000)) { $launcher.Kill($true); throw 'Desktop did not close normally' }
        if ($launcher.ExitCode -ne 0) { throw "Launcher exited $($launcher.ExitCode)" }
        $launcher.Dispose()
    }
}
