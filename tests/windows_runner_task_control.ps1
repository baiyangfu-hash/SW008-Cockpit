# TEMPORARY PR diagnostic. The default mode runs on a separate runner with
# no Cockpit installation. Read only one task without changing it or auditing.
param([Parameter(Mandatory)][string]$ReportPath, [switch]$ProductSnapshot)
$ErrorActionPreference = 'Stop'
$key = '6137a887b08bde613f10c2469a266d09ae1a4771d17512f64acba2c4d4d1e883'
function Hash([string]$Text) {
    [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData([Text.Encoding]::UTF8.GetBytes($Text))).ToLowerInvariant()
}
function Describe([xml]$Definition) {
    $node = $Definition.DocumentElement
    $sections = [ordered]@{}
    foreach ($child in $node.ChildNodes) {
        if ($child.NodeType -eq 'Element') { $sections[$child.LocalName] = Hash $child.OuterXml }
    }
    $leaves = @(foreach ($leaf in $node.SelectNodes("*[local-name()='Triggers']//*[not(*)]")) {
        $value = if ($leaf.LocalName -in 'StartBoundary','EndBoundary' -and $leaf.InnerText -match '^\d{4}-\d{2}-\d{2}T[\d:\.Z+\-]+$') {
            $leaf.InnerText
        } else { Hash $leaf.InnerText }
        @{trigger=$leaf.ParentNode.LocalName; leaf=$leaf.LocalName; value=$value}
    })
    $security = @(foreach ($leaf in $node.SelectNodes("*[local-name()='Principals']//*[not(*)]")) {
        $value = if ($leaf.InnerText -match '^S-1-5-(18|19|20|32-544)$' -or $leaf.LocalName -in 'LogonType','RunLevel') {
            $leaf.InnerText
        } else { Hash $leaf.InnerText }
        @{field=$leaf.LocalName; value=$value}
    })
    @{sections=$sections; triggerLeaves=$leaves; principal=$security}
}
function ImageProof([string]$Image) {
    $dir = [Environment]::SystemDirectory
    $expanded = [Environment]::ExpandEnvironmentVariables($Image)
    if ([IO.Path]::IsPathRooted($expanded)) { $path = [IO.Path]::GetFullPath($expanded) }
    elseif ($expanded -match '^[\w.-]+\.(exe|dll)$') { $path = Join-Path $dir $expanded }
    else { return @{status='unresolved'} }
    if (-not $path.StartsWith($dir+'\',[StringComparison]::OrdinalIgnoreCase)) { return @{status='not-system-directory'} }
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return @{status='missing'} }
    $signature = Get-AuthenticodeSignature -LiteralPath $path
    $microsoft = $signature.Status -eq 'Valid' -and $signature.SignerCertificate.Subject -match '(?:^|,\s*)O=Microsoft Corporation(?:,|$)'
    $proof = @{status=[string]$signature.Status; microsoft=$microsoft; fileSha256=(Get-FileHash -LiteralPath $path).Hash}
    if ($microsoft) { $proof['image']=[IO.Path]::GetFileName($path) }
    $proof
}
function Sample($Task) {
    [xml]$definition = $Task.Xml
    $report = Describe $definition
    $report['utc'] = [DateTime]::UtcNow.ToString('o')
    $report['enabled'] = [bool]$Task.Enabled
    try {
        $file = Join-Path ([Environment]::SystemDirectory) ('Tasks\' + $Task.Path.TrimStart('\'))
        $acl = Get-Acl -LiteralPath $file
        $report['fileAcl'] = Hash $acl.Sddl
        $report['aclProtected'] = $acl.AreAccessRulesProtected
        $report['schedulerAcl'] = Hash ($Task.GetSecurityDescriptor(7))
    } catch { $report['aclError'] = $_.Exception.GetType().Name }
    $report['actions'] = @(foreach ($action in $definition.DocumentElement.SelectNodes("*[local-name()='Actions']/*")) {
        try {
            switch ($action.LocalName) {
                Exec { ImageProof ($action.SelectSingleNode("*[local-name()='Command']").InnerText) }
                ComHandler {
                    $clsid = [Guid]::Parse($action.SelectSingleNode("*[local-name()='ClassId']").InnerText).ToString('B')
                    $machine = [Microsoft.Win32.Registry]::LocalMachine.OpenSubKey('Software\Classes\CLSID\'+$clsid+'\InprocServer32')
                    $effective = [Microsoft.Win32.Registry]::ClassesRoot.OpenSubKey('CLSID\'+$clsid+'\InprocServer32')
                    if ($machine -and $effective -and $machine.GetValue('') -ceq $effective.GetValue('')) {
                        ImageProof ([string]$machine.GetValue(''))
                    } else { @{status='COM mapping unresolved'} }
                }
                default { @{status='unsupported action'} }
            }
        } catch { @{status='error'; type=$_.Exception.GetType().Name} }
    })
    $report
}
$clock = [Diagnostics.Stopwatch]::StartNew()
$start = if ($ProductSnapshot) { (Get-Date).AddMinutes(-15) } else { (Get-Date).AddMinutes(-3) }
$svc = New-Object -ComObject Schedule.Service
$svc.Connect()
$queue = [Collections.Generic.Stack[object]]::new()
$queue.Push($svc.GetFolder('\'))
$match = $null
while ($queue.Count -and -not $match) {
    $folder = $queue.Pop()
    foreach ($task in $folder.GetTasks(1)) {
        if ((Hash $task.Path) -ceq $key) { $match = $task; break }
    }
    foreach ($child in $folder.GetFolders(0)) { $queue.Push($child) }
}
$report = @{image=$env:ImageOS; imageVersion=$env:ImageVersion; pathSha256=$key; found=($null -ne $match); noApp=(-not $ProductSnapshot)}
if ($match) {
    $path = [string]$match.Path
    if ($path -match '^\\Microsoft\\Windows(\\[\w .()\-]+)+$') { $report['nativeNamespacePath'] = $path }
    $times = if ($ProductSnapshot) { @(0) } else { @(0, 15, 30, 60, 120, 210, 330) }
    $report['samples'] = @(foreach ($second in @($times)) {
        $pause = [Math]::Ceiling($second - $clock.Elapsed.TotalSeconds)
        if ($pause -gt 0) { Start-Sleep -Seconds $pause }
        $cut = $path.LastIndexOf('\')
        $taskFolder = if ($cut -eq 0) { '\' } else { $path.Substring(0,$cut) }
        try { Sample ($svc.GetFolder($taskFolder).GetTask($path.Substring($cut+1))) }
        catch { @{utc=[DateTime]::UtcNow.ToString('o'); error=$_.Exception.GetType().Name} }
    })
    try {
        $report['events'] = @(foreach ($event in (Get-WinEvent -FilterHashtable @{LogName='Security'; ID=4702; StartTime=$start})) {
            $eventData = @{}
            foreach ($field in ([xml]$event.ToXml()).Event.EventData.Data) { $eventData[[string]$field.Name] = [string]$field.'#text' }
            if ($eventData['TaskName'] -cne $path) { continue }
            $subject = $eventData['SubjectUserSid']
            if ($subject -notmatch '^S-1-5-(18|19|20)$') { $subject = Hash $subject }
            $row = @{utc=$event.TimeCreated.ToUniversalTime().ToString('o'); subject=$subject; id=4702}
            if ($eventData['TaskContentNew']) { $row['newDefinition'] = Describe ([xml]$eventData['TaskContentNew']) }
            if ($eventData['ClientProcessId'] -match '^[1-9]\d*$') {
                $row['clientPidSha256'] = Hash $eventData['ClientProcessId']
                $proc = Get-Process -Id ([int]$eventData['ClientProcessId']) -ErrorAction SilentlyContinue
                try {
                    if ($proc -and $proc.Path -and $proc.StartTime -le $event.TimeCreated) { $row['client'] = ImageProof $proc.Path }
                } catch { $row['clientStatus'] = $_.Exception.GetType().Name }
            }
            $row
        })
    } catch { $report['auditStatus'] = $_.FullyQualifiedErrorId.Split(',')[0] }
}
$report | ConvertTo-Json -Depth 12 | Set-Content -Encoding utf8 -LiteralPath $ReportPath
