[CmdletBinding(SupportsShouldProcess)]
param()
$ErrorActionPreference = "Stop"
$owners = @(Get-NetTCPConnection -State Listen -ErrorAction Stop | Where-Object LocalPort -eq 8089)
if ($owners.Count -eq 0) { Write-Output "8089 is already stopped"; return }
if ($owners.Count -ne 1 -or $owners[0].LocalAddress -ne "127.0.0.1") { throw "Unrecognized listener on port 8089" }
$targetPid = $owners[0].OwningProcess
$mode = "check"
if ($PSCmdlet.ShouldProcess("127.0.0.1:8089 (PID $targetPid)", "Stop the identified FlyingRAG embedding server")) { $mode = "stop" }
& "C:\RAG_Acer\venv\Scripts\python.exe" -B (Join-Path $PSScriptRoot "stop_all.py") $targetPid $mode
if ($LASTEXITCODE -ne 0) { throw "Stop validation or execution failed" }
