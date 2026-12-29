[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$ErrorActionPreference = 'Continue'
$last = (Get-Date).AddSeconds(-2)
while ($true) {
    try {
        $events = Get-WinEvent -FilterHashtable @{LogName='Security'; Id=4624,4625; StartTime=$last} `
                               -MaxEvents 50 -ErrorAction SilentlyContinue
        foreach ($e in $events) {
            if ($e.TimeCreated -le $last) { continue }
            $last = $e.TimeCreated
            $lt = 0
            try {
                # 4624: LogonType is property #8   |   4625: LogonType is property #10
                if ($e.Id -eq 4624 -and $e.Properties.Count -gt 8) {
                    [int]::TryParse([string]$e.Properties[8].Value,  [ref]$lt) | Out-Null
                } elseif ($e.Id -eq 4625 -and $e.Properties.Count -gt 10) {
                    [int]::TryParse([string]$e.Properties[10].Value, [ref]$lt) | Out-Null
                }
            } catch {}
            [ordered]@{
                Time      = $e.TimeCreated.ToString('o')
                Id        = [int]$e.Id
                LogonType = $lt
            } | ConvertTo-Json -Compress
        }
    } catch { }
    Start-Sleep -Milliseconds 500
}