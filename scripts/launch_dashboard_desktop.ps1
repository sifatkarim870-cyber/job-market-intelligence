$ErrorActionPreference = 'SilentlyContinue'
$repoRoot = 'D:\Research_Project\JobMarketAnalysisPlatform\DataBase\job-market-intel'
$pythonw = Join-Path $repoRoot '.venv\Scripts\pythonw.exe'
$script = Join-Path $repoRoot 'scripts\run_dashboard.py'
$url = 'http://127.0.0.1:8505'
$healthUrl = "$url/api/health"

$isRunning = $false
try {
    $resp = Invoke-WebRequest -Uri $healthUrl -TimeoutSec 2 -UseBasicParsing
    if ($resp.StatusCode -eq 200) { $isRunning = $true }
} catch {
    $isRunning = $false
}

if (-not $isRunning) {
    Start-Process -FilePath $pythonw -ArgumentList "`"$script`" --no-browser --port 8505" -WorkingDirectory $repoRoot -WindowStyle Hidden
    for ($i = 0; $i -lt 20; $i++) {
        Start-Sleep -Milliseconds 250
        try {
            $resp = Invoke-WebRequest -Uri $healthUrl -TimeoutSec 1 -UseBasicParsing
            if ($resp.StatusCode -eq 200) { break }
        } catch {}
    }
}

Start-Process $url
