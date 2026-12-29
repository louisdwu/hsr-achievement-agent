<#
On-demand bridge from Linux SSH (Session 0) to the interactive desktop (Session 1)
on Windows. No resident process: -Trigger creates a single interactive scheduled
task, whose body executes one queued command and deletes the task when done.
#>
param(
    [switch]$Trigger,
    [switch]$WaitResponse,
    [int]$WaitSeconds = 90,
    [string]$Root = 'C:\Games\hsr-achievement-agent'
)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)

$TaskName = 'HSRAchievementAgentRemoteBridge'
$Dir = Join-Path $Root '.remote'
$ReqPath = Join-Path $Dir 'request.json'
$ResPath = Join-Path $Dir 'response.json'
$RunCmdPath = Join-Path $Dir 'run.cmd'
$OutPath = Join-Path $Dir 'stdout.txt'
$ErrPath = Join-Path $Dir 'stderr.txt'
$ExitPath = Join-Path $Dir 'exitcode.txt'
$ScriptPath = $PSCommandPath

function Write-Response {
    param([hashtable]$Payload)
    $json = $Payload | ConvertTo-Json -Depth 6 -Compress
    [System.IO.File]::WriteAllText($ResPath, $json, (New-Object System.Text.UTF8Encoding($false)))
}

if ($WaitResponse) {
    $deadline = (Get-Date).AddSeconds($WaitSeconds)
    while ((Get-Date) -lt $deadline) {
        if (Test-Path $ResPath) {
            $raw = [System.IO.File]::ReadAllText($ResPath, [System.Text.Encoding]::UTF8)
            if ($raw.Trim().StartsWith('{')) {
                Write-Output $raw
                exit 0
            }
        }
        Start-Sleep -Milliseconds 400
    }
    Write-Output '{"ok":false,"error":"bridge wait timeout"}'
    exit 2
}

if ($Trigger) {
    New-Item -ItemType Directory -Force -Path $Dir | Out-Null
    foreach ($f in @($ResPath, $OutPath, $ErrPath, $ExitPath)) {
        if (Test-Path $f) { Remove-Item -Force $f }
    }
    $start = (Get-Date).AddMinutes(2).ToString('HH:mm')
    $VbsPath = Join-Path $Dir 'launch.vbs'
    $vbs = 'CreateObject("WScript.Shell").Run "powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File ""' + $ScriptPath + '""", 0, False'
    [System.IO.File]::WriteAllText($VbsPath, $vbs, [System.Text.Encoding]::ASCII)
    $action = 'wscript.exe //B //NoLogo ' + $VbsPath
    $ErrorActionPreference = 'Continue'
    & schtasks /delete /tn $TaskName /f 2>$null | Out-Null
    $ErrorActionPreference = 'Stop'
    & schtasks /create /tn $TaskName /sc once /st $start /ru Admin /rl HIGHEST /it /tr $action /f
    if ($LASTEXITCODE -ne 0) { throw "schtasks /create failed ($LASTEXITCODE)" }
    & schtasks /run /tn $TaskName
    if ($LASTEXITCODE -ne 0) { throw "schtasks /run failed ($LASTEXITCODE)" }
    Write-Output 'triggered'
    exit 0
}

# --- Session 1 execution body ---
$sw = [System.Diagnostics.Stopwatch]::StartNew()
$reqId = 'unknown'
try {
    if (-not (Test-Path $ReqPath)) { throw 'request.json missing' }
    $req = [System.IO.File]::ReadAllText($ReqPath, [System.Text.Encoding]::UTF8) | ConvertFrom-Json
    $reqId = [string]$req.id
    $timeout = if ($req.timeout) { [int]$req.timeout } else { 120 }

    $batch = @(
        '@echo off',
        'chcp 65001 >nul',
        'set PYTHONUTF8=1',
        ('cd /d ' + $Root),
        [string]$req.command,
        ('> "' + $ExitPath + '" echo %ERRORLEVEL%'),
        'exit /b %ERRORLEVEL%'
    ) -join "`r`n"
    [System.IO.File]::WriteAllText($RunCmdPath, $batch, (New-Object System.Text.UTF8Encoding($false)))

    $proc = Start-Process -FilePath "$env:SystemRoot\System32\cmd.exe" `
        -ArgumentList '/c', ('"' + $RunCmdPath + '"') `
        -WorkingDirectory $Root `
        -RedirectStandardOutput $OutPath `
        -RedirectStandardError $ErrPath `
        -NoNewWindow -PassThru
    $timedOut = -not $proc.WaitForExit($timeout * 1000)
    if ($timedOut) {
        try { $proc.Kill() } catch {}
        $proc.WaitForExit(3000) | Out-Null
    }
    $proc.Refresh()
    $exitCode = if (Test-Path $ExitPath) {
        [int]([System.IO.File]::ReadAllText($ExitPath)).Trim()
    } else { $proc.ExitCode }
    $stdout = if (Test-Path $OutPath) { [System.IO.File]::ReadAllText($OutPath, [System.Text.Encoding]::UTF8) } else { '' }
    $stderr = if (Test-Path $ErrPath) { [System.IO.File]::ReadAllText($ErrPath, [System.Text.Encoding]::UTF8) } else { '' }

    Write-Response @{
        id = $reqId
        ok = (-not $timedOut)
        exit_code = $exitCode
        timed_out = $timedOut
        session_id = [System.Diagnostics.Process]::GetCurrentProcess().SessionId
        duration_ms = [int]$sw.ElapsedMilliseconds
        stdout = $stdout
        stderr = $stderr
        finished_at = (Get-Date).ToString('o')
    }
} catch {
    Write-Response @{
        id = $reqId
        ok = $false
        error = [string]$_.Exception.Message
        session_id = [System.Diagnostics.Process]::GetCurrentProcess().SessionId
        duration_ms = [int]$sw.ElapsedMilliseconds
    }
} finally {
    $ErrorActionPreference = 'Continue'
    & schtasks /delete /tn $TaskName /f 2>$null | Out-Null
}
