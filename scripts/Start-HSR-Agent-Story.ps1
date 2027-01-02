# One-click launcher for hsr-agent auto-story on Windows child session.
# LOCAL-ONLY: DO NOT include in upstream PRs.
# 1. Ensures Lumine2-9070GRE's Stelle.exe / pc_bridge.py (127.0.0.1:27191) is up.
# 2. Verifies pc_bridge reports input_enabled=true and prints the game resolution.
# 3. Starts scripts/tools/pc_auto_story.py (A* minimap planning + pc_bridge RPC + audit_log).
# Closing / Ctrl+C releases held inputs cleanly and never kills StarRail.exe.
param(
    [string]$LumineRoot = "D:\Documents\Lumine2-9070GRE",
    [string]$BridgeHost = "127.0.0.1",
    [int]$BridgePort = 27191,
    [int]$MaxMinutes = 30,
    [int]$MaxSteps = 300,
    [int]$WaitSeconds = 90,
    [switch]$DryRun,
    [switch]$NoSkip
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$Runner = Join-Path $RepoRoot "scripts\tools\pc_auto_story.py"
$StelleExe = Join-Path $LumineRoot "Stelle.exe"

function Test-TcpPort([string]$HostName, [int]$Port) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $iar = $client.BeginConnect($HostName, $Port, $null, $null)
        if (-not $iar.AsyncWaitHandle.WaitOne(400, $false)) { return $false }
        $client.EndConnect($iar) | Out-Null
        return $true
    } catch {
        return $false
    } finally {
        $client.Close()
    }
}

# Pick best available Python interpreter
$Candidates = @(
    (Join-Path $RepoRoot ".venv\Scripts\python.exe"),
    (Join-Path $LumineRoot "standalone\windows-rocm-dev5\host\Scripts\python.exe")
)
$Python = $Candidates | Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $Python) {
    Write-Error "No Python interpreter found. Checked: $($Candidates -join ', ')"
    exit 2
}

Write-Host "[hsr-agent] Repo:   $RepoRoot"
Write-Host "[hsr-agent] Python: $Python"
Write-Host "[hsr-agent] Bridge: ${BridgeHost}:${BridgePort}"

if (-not (Test-TcpPort $BridgeHost $BridgePort)) {
    if (-not (Test-Path $StelleExe)) {
        Write-Error "pc_bridge is not running and Stelle.exe was not found at $StelleExe"
        exit 2
    }
    Write-Host "[hsr-agent] Starting Stelle.exe (brings up low-spec StarRail.exe + pc_bridge.py)..."
    Start-Process -FilePath $StelleExe -WorkingDirectory $LumineRoot
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-TcpPort $BridgeHost $BridgePort) { break }
        Start-Sleep -Seconds 2
    }
    if (-not (Test-TcpPort $BridgeHost $BridgePort)) {
        Write-Error "Timed out waiting ${WaitSeconds}s for pc_bridge on ${BridgeHost}:${BridgePort}."
        Write-Host "Please confirm Stelle.exe launched StarRail.exe cleanly inside the child session desktop."
        exit 1
    }
}

$env:HSR_BACKEND = "pc_bridge"
$env:HSR_PC_BRIDGE_HOST = $BridgeHost
$env:HSR_PC_BRIDGE_PORT = "$BridgePort"

# Quick status check
$StatusJson = & $Python -I -B -X utf8 (Join-Path $RepoRoot "scripts\backends\pc_bridge.py") status 2>&1
if ($LASTEXITCODE -ne 0) {
    Write-Error "Failed to query pc_bridge status: $StatusJson"
    exit 1
}
$Status = $StatusJson | ConvertFrom-Json
$Width = if ($null -ne $Status.details.width) { $Status.details.width } else { $Status.target.width }
$Height = if ($null -ne $Status.details.height) { $Status.details.height } else { $Status.target.height }
Write-Host "[hsr-agent] Connected: ${Width}x${Height}, input_enabled=$($Status.input_enabled), pid=$($Status.target.pid)"
if (-not $DryRun -and -not $Status.input_enabled) {
    Write-Error "pc_bridge is running read-only (input_enabled=false). Enable input in Stelle.exe first."
    exit 1
}

$PyArgs = @("-I", "-B", "-X", "utf8", $Runner, "--host", $BridgeHost, "--port", "$BridgePort", "--max-minutes", "$MaxMinutes", "--max-steps", "$MaxSteps")
if ($DryRun) { $PyArgs += "--dry-run" }
if ($NoSkip) { $PyArgs += "--no-skip" }

Write-Host "[hsr-agent] Launching pc_auto_story.py (Ctrl+C to stop safely)..."
& $Python @PyArgs
exit $LASTEXITCODE
