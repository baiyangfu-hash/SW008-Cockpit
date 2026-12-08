# Disposable hosted runner only. The existing dynamic WFP session filters each
# bundled image at ALE_AUTH_CONNECT_V4/V6 for every destination and port.
function Measure-AppNetwork([string]$Phase) {
    foreach ($site in $probeIps.Keys) {
        $ip = $probeIps[$site]
        $hostRc = Get-TrialTcpResult $hostPython $ip
        $appRc = Get-TrialTcpResult $bundledPython $ip
        $report.network += [ordered]@{
            utc=[datetime]::UtcNow.ToString('o'); phase=$Phase; host=$site; address=$ip
            port=443; host_tcp=$hostRc; bundle_tcp=$appRc
        }
        Save-Report
        if ($hostRc -ne 0) { throw "Host control lost connectivity: $site" }
        if ($Phase -eq 'blocked') {
            if ($appRc -notin @(10013,10060,10051,10065)) { throw "Unproven isolation for $site ($appRc)" }
        } elseif ($appRc -ne 0) { throw "App failed $Phase network control for $site" }
    }
}

function Assert-TraceReady {
    $log = 'Microsoft-Windows-Sysmon/Operational'
    $report.trace_preflight = 'NO_VERDICT'
    try {
        if (-not (Get-WinEvent -ListLog $log -ErrorAction Stop).IsEnabled) { throw 'Sysmon channel disabled' }
        $since = Get-Date
        $probe = Start-Process -FilePath $bundledPython -ArgumentList '-I','-B','-c','pass' -PassThru -Wait
        if ($probe.ExitCode -ne 0) { throw 'Sentinel process failed' }
        $deadline = [datetime]::UtcNow.AddSeconds(12)
        do {
            $events = @(Get-WinEvent -FilterHashtable @{LogName=$log;Id=1;StartTime=$since} -ErrorAction SilentlyContinue)
            foreach ($event in $events) {
                $fields = @{}
                foreach ($field in ([xml]$event.ToXml()).Event.EventData.Data) { $fields[$field.Name] = $field.InnerText }
                if ($fields.ProcessId -eq [string]$probe.Id -and $fields.Image -ieq $bundledPython -and
                    $fields.ProcessGuid -and $fields.ParentProcessGuid) {
                    $report.trace_preflight = 'PASS'
                    Save-Report
                    return
                }
            }
            Start-Sleep -Milliseconds 300
        } until ([datetime]::UtcNow -ge $deadline)
        throw 'No attributable Event 1 for the package sentinel'
    } catch {
        $report.verdict = 'NO_VERDICT'
        Save-Report
        throw "NO_VERDICT: process trace unavailable: $($_.Exception.Message)"
    }
}

function Read-AppDescendants([datetime]$Since, [datetime]$Until) {
    # Sysmon event 1 maps even short-lived children to process GUIDs. An absent
    # provider, missing controls or unfiltered helper leaves the run inconclusive.
    $records = Get-WinEvent -FilterHashtable @{
        LogName='Microsoft-Windows-Sysmon/Operational'; Id=1; StartTime=$Since; EndTime=$Until
    } -Oldest -ErrorAction Stop
    $descendants = @{}
    $images = @{}
    $guiPids = @()
    $prefix = $Bundle.TrimEnd('\') + '\'
    foreach ($record in $records) {
        $fields = @{}
        foreach ($d in ([xml]$record.ToXml()).Event.EventData.Data) { $fields[$d.Name] = $d.InnerText }
        $path = $fields.Image
        if (-not $path) { throw 'Process creation event missing image' }
        $inside = $path.StartsWith($prefix,[StringComparison]::OrdinalIgnoreCase)
        if ($inside -or $descendants.ContainsKey($fields.ParentProcessGuid)) {
            $descendants[$fields.ProcessGuid] = $true
            $images[$path] = $true
            if ($inside -and $path -ieq (Join-Path $Bundle 'runtime/pythonw.exe')) {
                $guiPids += [int]$fields.ProcessId
            }
        }
    }
    $unexpected = @($images.Keys | Where-Object {$_ -notin $report.filtered_images})
    $report.observed_images = @($images.Keys | Sort-Object)
    $report.uncovered_images = $unexpected
    $report.observed_gui_pids = $guiPids
    Save-Report
    foreach ($check in $report.checks | Where-Object phase -eq blocked) {
        if ($check.gui_pid -notin $guiPids) { throw 'GUI process missing from process-creation evidence' }
    }
    foreach ($leaf in 'SW008-Cockpit-Trial.exe','python.exe','pythonw.exe','git.exe') {
        if ($leaf -notin @($images.Keys | ForEach-Object {Split-Path $_ -Leaf})) { throw "Missing process evidence: $leaf" }
    }
    if ($unexpected.Count) { throw 'Unfiltered descendant observed; outbound-isolation verdict withheld' }
}
