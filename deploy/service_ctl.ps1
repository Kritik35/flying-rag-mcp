<#
.SYNOPSIS
Operational service controller for FlyingRAG Persistent Loopback MCP (F41/F46).
Zero dependency on experimental temp/ or fixture/. Uses %LOCALAPPDATA%\FlyingRAG\persistent_mcp by default.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory=$true)]
    [ValidateSet('start','stop','status','rotate-token')]
    [string]$Action,
    [int]$Port = 18091,
    [ValidateSet('P1','P2')]
    [string]$SdkMode = 'P2',
    [ValidateSet('S1','compact','S2')]
    [string]$Format = ((Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'persistent-format.txt')).Trim()),
    [int]$MaxActive = 1,
    [int]$MaxQueue = 2,
    [int]$WaitReadySec = 45,
    [int]$StopTimeoutSec = 25,
    [string]$PythonExe = 'C:\RAG_Acer\runtimes\fr-um-004c-20261130\env-B\Scripts\python.exe',
    [string]$RepoDir = (Split-Path -Parent (Split-Path -Parent $PSCommandPath)),
    [string]$ExtraPythonPath = '',
    [string]$ConfigPath = 'C:\RAG_Acer\configs\config.yaml',
    [string]$StateDir = $(if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'FlyingRAG\persistent_mcp' } else { Join-Path $HOME 'AppData\Local\FlyingRAG\persistent_mcp' })
)

$ErrorActionPreference = 'Stop'
$LogDir = Join-Path $StateDir 'logs'
New-Item -ItemType Directory -Force -Path $StateDir, $LogDir | Out-Null

$LockFile  = Join-Path $StateDir "flyingrag_mcp_$Port.lock"
$MetaFile  = Join-Path $StateDir "flyingrag_mcp_$Port.meta.json"
$StopFile  = Join-Path $StateDir "flyingrag_mcp_$Port.stop"
$TokenFile = Join-Path $StateDir "flyingrag_mcp_$Port.token.json"
$StdOutLog = Join-Path $LogDir "persistent_mcp_$Port.stdout.log"
$StdErrLog = Join-Path $LogDir "persistent_mcp_$Port.stderr.log"

$PyPath = if ($ExtraPythonPath) { "$ExtraPythonPath;$RepoDir" } else { "$RepoDir" }

function Get-RunningOwnerPid {
    if (-not (Test-Path $MetaFile)) { return $null }
    try {
        $meta = Get-Content -Raw -Encoding UTF8 $MetaFile | ConvertFrom-Json
        $pidVal = [int]$meta.pid
        $proc = Get-CimInstance Win32_Process -Filter "ProcessId = $pidVal" -ErrorAction SilentlyContinue
        if ($proc -and $proc.CommandLine -match 'persistent_service\.py') {
            return $pidVal
        }
        return $null
    } catch {
        return $null
    }
}

function Invoke-RotateLog([string]$LogPath, [int]$MaxBytes = 5242880, [int]$Keep = 3) {
    if ((Test-Path $LogPath) -and ((Get-Item $LogPath).Length -gt $MaxBytes)) {
        for ($i = $Keep; $i -ge 2; $i--) {
            $src = "$LogPath.$($i - 1)"
            $dst = "$LogPath.$i"
            if (Test-Path $src) { Move-Item -Force $src $dst }
        }
        Move-Item -Force $LogPath "$LogPath.1"
    }
}

function Ensure-CanonicalToken([bool]$ForceRotate) {
    $env:PYTHONPATH = $PyPath
    & $PythonExe -B -c @"
import os, secrets
from pathlib import Path
from rag_server.security import write_token_file_atomic, read_token_file, verify_owner_only_acl
p = Path(r'$TokenFile')
force = '$($ForceRotate.ToString().ToLower())' == 'true'
if force or not p.exists():
    write_token_file_atomic(p, port=$Port, read_token=secrets.token_urlsafe(32))
    print('TOKEN_WRITTEN')
else:
    _ = read_token_file(p)
    print('TOKEN_REUSED')
acl = verify_owner_only_acl(p)
assert acl['ok'], f'Invalid token ACL: {acl}'
"@
    if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
}

if ($Action -eq 'rotate-token') {
    Ensure-CanonicalToken $true
    Write-Output "Token rotated atomically at $TokenFile (running server keeps previous token until restart)."
    exit 0
}

$healthScript = Join-Path $RepoDir 'deploy\health_check.py'

if ($Action -eq 'status') {
    $env:PYTHONPATH = $PyPath
    & $PythonExe -B $healthScript --url "http://127.0.0.1:$Port/health" --token-file $TokenFile --lock-file $LockFile
    exit $LASTEXITCODE
}

if ($Action -eq 'stop') {
    $ownerPid = Get-RunningOwnerPid
    if (-not $ownerPid) {
        # Fallback if lock exists without valid running PID
        if (-not (Test-Path $LockFile)) {
            if (Test-Path $StopFile) { Remove-Item -Force $StopFile -ErrorAction SilentlyContinue }
            Write-Output "Service on port $Port is not running."
            exit 0
        }
    }
    New-Item -ItemType File -Force -Path $StopFile | Out-Null
    $deadline = (Get-Date).AddSeconds($StopTimeoutSec)
    while ((Get-Date) -lt $deadline) {
        $alive = Get-RunningOwnerPid
        if (-not $alive) {
            if (Test-Path $StopFile) { Remove-Item -Force $StopFile -ErrorAction SilentlyContinue }
            Write-Output "Service on port $Port stopped cleanly (process exit verified)."
            exit 0
        }
        Start-Sleep -Milliseconds 250
    }
    [Console]::Error.WriteLine("STOP_FAILED: Service PID $(Get-RunningOwnerPid) did not exit within ${StopTimeoutSec}s; stop-file retained.")
    exit 2
}

if ($Action -eq 'start') {
    $existingPid = Get-RunningOwnerPid
    if ($existingPid) {
        [Console]::Error.WriteLine("ALREADY_RUNNING: FlyingRAG persistent service already active on PID=$existingPid (port $Port).")
        exit 1
    }
    # Clear stale stop-file only after confirming no live owner process
    if (Test-Path $StopFile) { Remove-Item -Force $StopFile }

    Ensure-CanonicalToken $false
    Invoke-RotateLog $StdOutLog

    $env:PYTHONNOUSERSITE = '1'
    $env:PYTHONDONTWRITEBYTECODE = '1'
    $env:PYTHONUTF8 = '1'
    $env:NO_PROXY = '*'
    $env:FLYING_RAG_CONFIG = $ConfigPath
    $env:PYTHONPATH = $PyPath

    $srvScript = Join-Path $RepoDir 'rag_server\persistent_service.py'
    $cmdArgsList = @(
        '-B', "`"$srvScript`"",
        '--port', "$Port",
        '--readonly-lancedb',
        '--sdk-mode', $SdkMode,
        '--format', $Format,
        '--max-active', "$MaxActive",
        '--max-queue', "$MaxQueue",
        '--config', "`"$ConfigPath`"",
        '--state-dir', "`"$StateDir`"",
        '--lock-file', "`"$LockFile`"",
        '--token-file', "`"$TokenFile`"",
        '--stop-file', "`"$StopFile`"",
        '--log-file', "`"$StdErrLog`""
    )
    if ($ExtraPythonPath) {
        $cmdArgsList += @('--extra-pythonpath', "`"$ExtraPythonPath`"")
    }
    $cmdLine = "`"$PythonExe`" " + ($cmdArgsList -join ' ')
    $startup = New-CimInstance -ClassName Win32_ProcessStartup -Property @{ ShowWindow = [uint16]0 } -ClientOnly
    $create = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{
        CommandLine = $cmdLine
        CurrentDirectory = $RepoDir
        ProcessStartupInformation = $startup
    }
    if ($create.ReturnValue -ne 0 -or -not $create.ProcessId) {
        [Console]::Error.WriteLine("START_FAILED: Win32_Process.Create returned $($create.ReturnValue).")
        exit 3
    }
    $startedPid = [int]$create.ProcessId

    $readyDeadline = (Get-Date).AddSeconds($WaitReadySec)
    $readyOk = $false
    while ((Get-Date) -lt $readyDeadline) {
        $alive = Get-Process -Id $startedPid -ErrorAction SilentlyContinue
        if (-not $alive) {
            [Console]::Error.WriteLine("START_FAILED: Persistent service PID=$startedPid exited early. Check $StdErrLog.")
            exit 3
        }
        & $PythonExe -B $healthScript --url "http://127.0.0.1:$Port/health" --token-file $TokenFile --lock-file $LockFile --expected-pid $startedPid 2>$null | Out-Null
        if ($LASTEXITCODE -eq 0) {
            $readyOk = $true
            break
        }
        Start-Sleep -Milliseconds 300
    }
    if (-not $readyOk) {
        [Console]::Error.WriteLine("START_TIMEOUT: Service PID=$startedPid did not become healthy within ${WaitReadySec}s.")
        exit 4
    }
    Write-Output "Started FlyingRAG persistent service PID=$startedPid on 127.0.0.1:$Port ($SdkMode/$Format, max_active=$MaxActive, max_queue=$MaxQueue)."
    exit 0
}
