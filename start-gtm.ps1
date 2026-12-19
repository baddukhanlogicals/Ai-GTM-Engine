param([switch]$OpenN8n)

$Root = "D:\ai-gtm-engine"
$AgentDir = Join-Path $Root "agent-service"
$DemoUrl = "http://localhost:8000/v3"
$N8nUrl = "http://localhost:5678"

function Test-PortOpen {
    param([int]$Port)
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $ar = $client.BeginConnect("127.0.0.1", $Port, $null, $null)
        if ($ar.AsyncWaitHandle.WaitOne(400, $false)) {
            $client.EndConnect($ar)
            return $true
        }
        return $false
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

function Start-EncodedWindow {
    param([string]$ScriptText)
    $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($ScriptText))
    Start-Process powershell -ArgumentList @("-NoExit", "-EncodedCommand", $enc)
}

Write-Host "=== AI GTM Engine Launcher ===" -ForegroundColor Cyan

# 1) FastAPI Backend (port 8000)
if (Test-PortOpen 8000) {
    Write-Host "[OK] FastAPI already running on port 8000." -ForegroundColor Green
} else {
    $pyExe = Join-Path $AgentDir "venv\Scripts\python.exe"
    if (-not (Test-Path $pyExe)) { $pyExe = "python" }
    Write-Host "[..] Starting FastAPI backend (port 8000)..." -ForegroundColor Yellow
    $apiCmd = "`$Host.UI.RawUI.WindowTitle='AI GTM - FastAPI (8000)'; Set-Location '$AgentDir'; & '$pyExe' -m uvicorn main:app --host 127.0.0.1 --port 8000 --reload"
    Start-EncodedWindow $apiCmd
}

# 2) Self-hosted n8n (port 5678)
if (Test-PortOpen 5678) {
    Write-Host "[OK] n8n already running on port 5678." -ForegroundColor Green
} else {
    $n8nUserFolder = $env:N8N_USER_FOLDER
    if (-not $n8nUserFolder) {
        $n8nUserFolder = [Environment]::GetEnvironmentVariable("N8N_USER_FOLDER", "User")
    }
    if (-not $n8nUserFolder) {
        $db = Get-ChildItem -Path $Root -Filter "database.sqlite" -Recurse -Depth 3 -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($db) {
            if ($db.Directory.Name -eq ".n8n") {
                $n8nUserFolder = $db.Directory.Parent.FullName
            } else {
                Write-Host "[!] Found n8n DB at $($db.FullName). If workflows look empty, check N8N_USER_FOLDER." -ForegroundColor Yellow
            }
        }
    }
    $n8nBin = if (Get-Command n8n -ErrorAction SilentlyContinue) { "n8n" } else { "npx n8n" }
    $envPart = ""
    if ($n8nUserFolder) {
        $escFolder = $n8nUserFolder.Replace("'", "''")
        $envPart = "`$env:N8N_USER_FOLDER='$escFolder'; Write-Host 'N8N_USER_FOLDER=' `$env:N8N_USER_FOLDER -ForegroundColor DarkGray; "
    }
    Write-Host "[..] Starting n8n orchestrator (port 5678)..." -ForegroundColor Yellow
    $n8nCmd = "`$Host.UI.RawUI.WindowTitle='AI GTM - n8n (5678)'; Set-Location '$Root'; ${envPart}${n8nBin}"
    Start-EncodedWindow $n8nCmd
}

# 3) Wait up to 60s for both services
Write-Host "[..] Waiting for services to become ready..." -ForegroundColor Yellow
$apiReady = $false
$n8nReady = $false
for ($i = 0; $i -lt 60; $i++) {
    if (-not $apiReady) {
        try {
            $h = Invoke-RestMethod "http://127.0.0.1:8000/health" -TimeoutSec 2 -ErrorAction Stop
            if ($h.status -eq "ok") {
                $apiReady = $true
                Write-Host "[OK] FastAPI /health ready ($($h.model))" -ForegroundColor Green
            }
        } catch {}
    }
    if (-not $n8nReady -and (Test-PortOpen 5678)) {
        $n8nReady = $true
        Write-Host "[OK] n8n listening on port 5678" -ForegroundColor Green
    }
    if ($apiReady -and $n8nReady) { break }
    Start-Sleep -Seconds 1
}

if (-not $apiReady) { Write-Host "[!] FastAPI did not respond within 60s. Check the FastAPI window." -ForegroundColor Red }
if (-not $n8nReady) { Write-Host "[!] n8n did not respond within 60s. Check the n8n window." -ForegroundColor Red }

# 4) Open demo UI in default browser
if ($apiReady) {
    Start-Process $DemoUrl
    Write-Host "[OK] Opened $DemoUrl" -ForegroundColor Cyan
}
if ($OpenN8n -and $n8nReady) {
    Start-Process $N8nUrl
    Write-Host "[OK] Opened $N8nUrl" -ForegroundColor Cyan
} else {
    Write-Host "     n8n editor: $N8nUrl" -ForegroundColor DarkGray
}

if (-not ($apiReady -and $n8nReady)) { exit 1 }
