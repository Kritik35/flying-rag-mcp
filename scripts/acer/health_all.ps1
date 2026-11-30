# Production Health-Check for Acer Aspire 3830TG RAG Node
$ErrorActionPreference = "Stop"

Write-Host "==================================================" -ForegroundColor Cyan
Write-Host "   Acer Aspire 3830TG RAG Node - Health Check     " -ForegroundColor Cyan
Write-Host "==================================================" -ForegroundColor Cyan

$serverUrl = "http://127.0.0.1:8089"
$overallStatus = "OK"

# 1. Check HTTP health
Write-Host -NoNewline "[1/4] Checking llama-server /health on $serverUrl ... "
try {
    $sw = [System.Diagnostics.Stopwatch]::StartNew()
    $healthResp = Invoke-RestMethod -Uri "$serverUrl/health" -Method Get -TimeoutSec 5
    $sw.Stop()
    if ($healthResp.status -eq "ok") {
        Write-Host "PASS ($($sw.ElapsedMilliseconds) ms)" -ForegroundColor Green
    } else {
        Write-Host "WARN (Unexpected status: $($healthResp.status))" -ForegroundColor Yellow
        $overallStatus = "WARN"
    }
} catch {
    Write-Host "FAIL ($($_.Exception.Message))" -ForegroundColor Red
    $overallStatus = "CRITICAL"
}

# 2. Check Embedding inference
if ($overallStatus -ne "CRITICAL") {
    Write-Host -NoNewline "[2/4] Testing 1024-d Embedding inference ... "
    try {
        $body = @{
            model = "Qwen3-Embedding-0.6B-Q8_0.gguf"
            input = @("Health check probe for Qwen3-Embedding on GT 540M")
        } | ConvertTo-Json

        $sw = [System.Diagnostics.Stopwatch]::StartNew()
        $embResp = Invoke-RestMethod -Uri "$serverUrl/v1/embeddings" -Method Post -Body $body -ContentType "application/json; charset=utf-8" -TimeoutSec 60
        $sw.Stop()

        $vec = $embResp.data[0].embedding
        $dim = $vec.Count
        if ($dim -eq 1024) {
            Write-Host "PASS (Dim=1024, Latency=$($sw.ElapsedMilliseconds) ms)" -ForegroundColor Green
        } else {
            Write-Host "FAIL (Unexpected dim: $dim)" -ForegroundColor Red
            $overallStatus = "CRITICAL"
        }
    } catch {
        Write-Host "FAIL ($($_.Exception.Message))" -ForegroundColor Red
        $overallStatus = "CRITICAL"
    }
}

# 3. Check Python venv and core packages
Write-Host -NoNewline "[3/4] Checking Python RAG runtime environment ... "
$pyPath = "C:\RAG_Acer\venv\Scripts\python.exe"
if (Test-Path $pyPath) {
    Write-Host "PASS ($pyPath)" -ForegroundColor Green
} else {
    Write-Host "FAIL (Virtual environment missing at $pyPath)" -ForegroundColor Red
    $overallStatus = "CRITICAL"
}

# 4. Check LanceDB and data directories
Write-Host -NoNewline "[4/4] Checking RAG storage directories ... "
$cfgDir = "C:\RAG_Acer\configs\config.yaml"
& $pyPath -B (Join-Path $PSScriptRoot "health_all.py") $cfgDir
if ($LASTEXITCODE -eq 0) {
    Write-Host "PASS" -ForegroundColor Green
} else {
    Write-Host "WARN (Missing data or config)" -ForegroundColor Yellow
    if ($overallStatus -eq "OK") { $overallStatus = "WARN" }
}

Write-Host "--------------------------------------------------"
if ($overallStatus -eq "OK") {
    Write-Host "Overall System Status: HEALTHY (ALL CHECKS PASSED)" -ForegroundColor Green
} elseif ($overallStatus -eq "WARN") {
    Write-Host "Overall System Status: WARNING" -ForegroundColor Yellow
} else {
    Write-Host "Overall System Status: CRITICAL ERROR" -ForegroundColor Red
}
Write-Host "=================================================="

if ($overallStatus -ne "OK") { exit 1 }
