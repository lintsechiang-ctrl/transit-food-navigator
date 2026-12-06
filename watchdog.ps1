param(
    [switch]$ScheduledCheck,
    [int]$PortOverride = 0,
    [string]$MutexName = "Local\TwTransitFoodWatchdog",
    [string]$LogSubDir = "logs"
)

$ErrorActionPreference = "Stop"

$ProjectDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$LogDir = Join-Path $ProjectDir $LogSubDir
if (-not (Test-Path -LiteralPath $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}

$WatchdogLog = Join-Path $LogDir "watchdog.log"
$WatchdogPrevLog = Join-Path $LogDir "watchdog.prev.log"
$ServerLog = Join-Path $LogDir "server.log"
$ServerPrevLog = Join-Path $LogDir "server.prev.log"
$ServerErrLog = Join-Path $LogDir "server.err.log"
$ServerErrPrevLog = Join-Path $LogDir "server.err.prev.log"
$WatchdogPidFile = Join-Path $LogDir "watchdog.pid"
$ServerPidFile = Join-Path $LogDir "server.pid"
$StopFlag = Join-Path $LogDir "stop.flag"
$ManualStopFlag = Join-Path $LogDir "manual_stop.flag"

if ($ScheduledCheck -and (Test-Path -LiteralPath $ManualStopFlag)) {
    exit 0
}
if (-not $ScheduledCheck) {
    Remove-Item -LiteralPath $ManualStopFlag -Force -ErrorAction SilentlyContinue
    Remove-Item -LiteralPath $StopFlag -Force -ErrorAction SilentlyContinue
}

$mutex = New-Object System.Threading.Mutex($false, $MutexName)
$hasHandle = $false
try {
    $hasHandle = $mutex.WaitOne(0, $false)
} catch [System.Threading.AbandonedMutexException] {
    $hasHandle = $true
}

if (-not $hasHandle) {
    $mutex.Dispose()
    exit 0
}

function Write-WatchdogLog {
    param([string]$Msg)
    $ts = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
    $line = "[$ts] $Msg"
    try {
        if (Test-Path -LiteralPath $WatchdogLog) {
            $item = Get-Item -LiteralPath $WatchdogLog -ErrorAction SilentlyContinue
            if ($item -and $item.Length -gt 5242880) {
                Move-Item -LiteralPath $WatchdogLog -Destination $WatchdogPrevLog -Force -ErrorAction SilentlyContinue
            }
        }
        [System.IO.File]::AppendAllText($WatchdogLog, $line + [Environment]::NewLine, [System.Text.Encoding]::UTF8)
    } catch {
    }
}

function Rotate-FilePair {
    param([string]$CurrentPath, [string]$PrevPath)
    if (Test-Path -LiteralPath $CurrentPath) {
        try {
            Move-Item -LiteralPath $CurrentPath -Destination $PrevPath -Force -ErrorAction Stop
        } catch {
        }
    }
}

function Resolve-AppPort {
    param([string]$BaseDir, [int]$Override)
    if ($Override -gt 0) {
        return $Override
    }
    $port = 8080
    $envPath = Join-Path $BaseDir ".env"
    if (Test-Path -LiteralPath $envPath) {
        try {
            $lines = Get-Content -LiteralPath $envPath -Encoding UTF8 -ErrorAction Stop
            foreach ($line in $lines) {
                if ($line -match '^\s*PORT\s*=\s*(\d+)\s*$') {
                    $parsed = [int]$Matches[1]
                    if ($parsed -gt 0 -and $parsed -le 65535) {
                        $port = $parsed
                    }
                }
            }
        } catch {
        }
    }
    return $port
}

function Resolve-PythonExe {
    param([string]$BaseDir)
    $venvPy = Join-Path $BaseDir ".venv\Scripts\python.exe"
    if (Test-Path -LiteralPath $venvPy) {
        return $venvPy
    }
    $embedPy = "d:\python-3.14.3-embed-amd64\python.exe"
    if (Test-Path -LiteralPath $embedPy) {
        return $embedPy
    }

    $candidates = @(
        @{ Exe = "py"; Args = @("-3", "-m", "venv", (Join-Path $BaseDir ".venv")) },
        @{ Exe = "python"; Args = @("-m", "venv", (Join-Path $BaseDir ".venv")) }
    )
    foreach ($cand in $candidates) {
        $cmd = Get-Command $cand.Exe -ErrorAction SilentlyContinue
        if ($cmd) {
            try {
                & $cmd.Source @($cand.Args) | Out-Null
                if (Test-Path -LiteralPath $venvPy) {
                    & $venvPy -m pip install --upgrade pip | Out-Null
                    & $venvPy -m pip install flask waitress requests python-dotenv cryptography | Out-Null
                    return $venvPy
                }
            } catch {
            }
        }
    }
    return $null
}

function Test-AppHealth {
    param([int]$TargetPort)
    try {
        $resp = Invoke-RestMethod -Uri "http://127.0.0.1:$TargetPort/api/health" -TimeoutSec 5 -ErrorAction Stop
        return [bool]($resp -and $resp.ok -eq $true)
    } catch {
        return $false
    }
}

function Wait-Interruptible {
    param([int]$Seconds)
    for ($i = 0; $i -lt $Seconds; $i++) {
        if (Test-Path -LiteralPath $StopFlag) {
            return $true
        }
        Start-Sleep -Seconds 1
    }
    return (Test-Path -LiteralPath $StopFlag)
}

function Stop-ProcessTree {
    param([int]$RootPid)
    try {
        $children = Get-CimInstance Win32_Process -Filter "ParentProcessId = $RootPid" -ErrorAction SilentlyContinue
        foreach ($c in $children) {
            if ($c.ProcessId -and $c.ProcessId -ne $PID) {
                Stop-ProcessTree -RootPid ([int]$c.ProcessId)
            }
        }
    } catch {
    }
    Stop-Process -Id $RootPid -Force -ErrorAction SilentlyContinue
}

try {
    Set-Content -LiteralPath $WatchdogPidFile -Value "$PID" -Encoding ASCII -Force
    $Port = Resolve-AppPort -BaseDir $ProjectDir -Override $PortOverride
    $PyExe = Resolve-PythonExe -BaseDir $ProjectDir
    if (-not $PyExe) {
        Write-WatchdogLog "ERROR: Python executable not found and automatic .venv creation failed."
        exit 1
    }

    Write-WatchdogLog "Watchdog started (PID=$PID, Port=$Port, Python=$PyExe)"

    $backoff = 3
    while (-not (Test-Path -LiteralPath $StopFlag)) {
        if (Test-AppHealth -TargetPort $Port) {
            Write-WatchdogLog "Port $Port is already serving healthy /api/health (external process). Monitoring in standby..."
            while (-not (Test-Path -LiteralPath $StopFlag)) {
                if (Wait-Interruptible -Seconds 10) { break }
                if (-not (Test-AppHealth -TargetPort $Port)) {
                    if (Wait-Interruptible -Seconds 3) { break }
                    if (-not (Test-AppHealth -TargetPort $Port)) {
                        Write-WatchdogLog "External process on port $Port stopped responding; taking over."
                        break
                    }
                }
            }
            if (Test-Path -LiteralPath $StopFlag) { break }
        }

        Rotate-FilePair -CurrentPath $ServerLog -PrevPath $ServerPrevLog
        Rotate-FilePair -CurrentPath $ServerErrLog -PrevPath $ServerErrPrevLog

        $env:PYTHONUNBUFFERED = "1"
        $env:PYTHONIOENCODING = "utf-8"
        if ($PortOverride -gt 0) {
            $env:PORT = "$PortOverride"
        }

        $proc = $null
        $startTime = Get-Date
        try {
            $proc = Start-Process -FilePath $PyExe `
                -ArgumentList @("-u", "backend\app.py") `
                -WorkingDirectory $ProjectDir `
                -WindowStyle Hidden `
                -PassThru `
                -RedirectStandardOutput $ServerLog `
                -RedirectStandardError $ServerErrLog
        } catch {
            Write-WatchdogLog "Failed to start backend\app.py: $($_.Exception.Message)"
            if (Wait-Interruptible -Seconds $backoff) { break }
            $backoff = [Math]::Min(30, $backoff * 2)
            continue
        }

        Set-Content -LiteralPath $ServerPidFile -Value "$($proc.Id)" -Encoding ASCII -Force
        Write-WatchdogLog "Started backend\app.py (PID=$($proc.Id), Port=$Port)"

        $lastHealthCheck = $startTime
        $consecutiveFailures = 0

        while (-not $proc.HasExited) {
            if (Wait-Interruptible -Seconds 5) {
                Write-WatchdogLog "Stop flag detected; stopping server PID $($proc.Id)."
                Stop-ProcessTree -RootPid $proc.Id
                break
            }
            $proc.Refresh()
            if ($proc.HasExited) { break }

            $now = Get-Date
            $uptimeSec = ($now - $startTime).TotalSeconds
            if ($uptimeSec -ge 25 -and (($now - $lastHealthCheck).TotalSeconds -ge 30)) {
                $lastHealthCheck = $now
                if (Test-AppHealth -TargetPort $Port) {
                    $consecutiveFailures = 0
                } else {
                    $consecutiveFailures++
                    Write-WatchdogLog "Health check failed ($consecutiveFailures/3) for PID $($proc.Id)."
                    if ($consecutiveFailures -ge 3) {
                        Write-WatchdogLog "Server PID $($proc.Id) unresponsive for 3 checks; forcing restart."
                        Stop-ProcessTree -RootPid $proc.Id
                        break
                    }
                }
            }
        }

        if (Test-Path -LiteralPath $ServerPidFile) {
            try {
                $recordedPid = (Get-Content -LiteralPath $ServerPidFile -ErrorAction SilentlyContinue | Select-Object -First 1).Trim()
                if ($recordedPid -eq "$($proc.Id)") {
                    Remove-Item -LiteralPath $ServerPidFile -Force -ErrorAction SilentlyContinue
                }
            } catch {
            }
        }

        if (Test-Path -LiteralPath $StopFlag) {
            Remove-Item -LiteralPath $StopFlag -Force -ErrorAction SilentlyContinue
            Write-WatchdogLog "Watchdog stopped cleanly."
            break
        }

        $proc.Refresh()
        $uptime = [Math]::Round(((Get-Date) - $startTime).TotalSeconds, 1)
        $exitCode = "unknown"
        try {
            if ($proc.HasExited) {
                $exitCode = $proc.ExitCode
            }
        } catch {
        }
        Write-WatchdogLog "backend\app.py exited (PID=$($proc.Id), ExitCode=$exitCode, Uptime=${uptime}s)."

        if (Test-Path -LiteralPath $ServerErrLog) {
            try {
                $errTail = Get-Content -LiteralPath $ServerErrLog -Tail 10 -Encoding UTF8 -ErrorAction SilentlyContinue
                foreach ($errLine in $errTail) {
                    if (-not [string]::IsNullOrWhiteSpace($errLine)) {
                        Write-WatchdogLog "  [stderr] $errLine"
                    }
                }
            } catch {
            }
        }

        if ($uptime -ge 60) {
            $backoff = 3
        } else {
            $backoff = [Math]::Min(30, $backoff * 2)
        }

        Write-WatchdogLog "Restarting in ${backoff}s..."
        if (Wait-Interruptible -Seconds $backoff) {
            Remove-Item -LiteralPath $StopFlag -Force -ErrorAction SilentlyContinue
            Write-WatchdogLog "Watchdog stopped cleanly during backoff."
            break
        }
    }

    if (Test-Path -LiteralPath $StopFlag) {
        Remove-Item -LiteralPath $StopFlag -Force -ErrorAction SilentlyContinue
    }
} finally {
    if (Test-Path -LiteralPath $WatchdogPidFile) {
        try {
            $recordedWp = (Get-Content -LiteralPath $WatchdogPidFile -ErrorAction SilentlyContinue | Select-Object -First 1).Trim()
            if ($recordedWp -eq "$PID") {
                Remove-Item -LiteralPath $WatchdogPidFile -Force -ErrorAction SilentlyContinue
            }
        } catch {
        }
    }
    try { $mutex.ReleaseMutex() } catch { }
    $mutex.Dispose()
}
