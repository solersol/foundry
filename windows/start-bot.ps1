# Foundry Telegram bot launcher (native Windows, no WSL).
#
# Runs  C:\foundry\.venv-bot\Scripts\python.exe C:\foundry\telegram\foundry_bot.py
# so you can check and start/stop the Vast instance from Telegram.
# The bot only makes outbound connections (long polling); it opens no port.
#
# Normally run by the "FoundryBot" scheduled task (see install.ps1).
# To run it by hand in a console for debugging:
#   powershell -ExecutionPolicy Bypass -File C:\foundry\windows\start-bot.ps1
#
# The bot reads its settings from C:\foundry\.env itself, at every start:
#   TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, VAST_ID, VAST_API_KEY,
#   LITELLM_MASTER_KEY, and the VAST_SSH_* values for /health.
# To apply a change to .env:
#   Stop-ScheduledTask FoundryBot; Start-ScheduledTask FoundryBot
#
# If the bot exits it is started again after 10 seconds.
#
# Logs: C:\foundry\logs\bot.log            (the bot itself: start here)
#       C:\foundry\logs\bot-launcher.log   (this launcher)
#       C:\foundry\logs\bot.err.log        (Python errors before logging starts)
#       C:\foundry\logs\bot.out.log        (console output, normally empty)
#
# This file is plain ASCII on purpose (Windows PowerShell 5.1 compatibility).

$ErrorActionPreference = 'Continue'

$Root    = Split-Path -Parent $PSScriptRoot
$EnvFile = Join-Path $Root '.env'
$Venv    = Join-Path $Root '.venv-bot'
$Python  = Join-Path $Venv 'Scripts\python.exe'
$Script  = Join-Path $Root 'telegram\foundry_bot.py'
$LogDir  = Join-Path $Root 'logs'
$Log     = Join-Path $LogDir 'bot-launcher.log'
$OutFile = Join-Path $LogDir 'bot.out.log'
$ErrFile = Join-Path $LogDir 'bot.err.log'
$RestartSeconds = 10

if (-not (Test-Path -LiteralPath $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}

function Write-Log {
    param([string]$Message)
    $line = '{0} [bot-launcher] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    try { Add-Content -LiteralPath $Log -Value $line -Encoding ASCII } catch { }
    Write-Host $line
}

function Read-DotEnv {
    # KEY=VALUE lines; '#' comments; optional quotes; unfilled ${PLACEHOLDER}
    # values are treated as not set.
    param([string]$Path)
    $values = @{}
    if (-not (Test-Path -LiteralPath $Path)) { return $values }
    foreach ($raw in [System.IO.File]::ReadAllLines($Path)) {
        $line = $raw.Trim()
        if ($line -eq '' -or $line.StartsWith('#')) { continue }
        if ($line.StartsWith('export ')) { $line = $line.Substring(7) }
        $eq = $line.IndexOf('=')
        if ($eq -lt 1) { continue }
        $key = $line.Substring(0, $eq).Trim()
        $val = $line.Substring($eq + 1).Trim()
        if ($key -notmatch '^[A-Za-z_][A-Za-z0-9_]*$') { continue }
        if ($val.Length -ge 2) {
            $first = $val.Substring(0, 1)
            $last  = $val.Substring($val.Length - 1, 1)
            if (($first -eq '"' -and $last -eq '"') -or ($first -eq "'" -and $last -eq "'")) {
                $val = $val.Substring(1, $val.Length - 2)
            }
        }
        if ($val -match '^\$\{.*\}$') { continue }
        $values[$key] = $val
    }
    return $values
}

function Rotate-File {
    # Start-Process truncates its redirect targets, so keep one previous copy.
    param([string]$Path)
    try {
        if ((Test-Path -LiteralPath $Path) -and ((Get-Item -LiteralPath $Path).Length -gt 0)) {
            Move-Item -LiteralPath $Path -Destination ($Path + '.prev') -Force
        }
    } catch { }
}

Write-Log ('starting (pid {0}, root {1})' -f $PID, $Root)

if (-not (Test-Path -LiteralPath $Python) -or -not (Test-Path -LiteralPath $Script)) {
    Write-Log ('{0} or {1} is missing. Run windows\install.ps1.' -f $Python, $Script)
    exit 1
}

# Python on Windows defaults to a legacy code page when output is redirected.
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUNBUFFERED = '1'

$lastProblem = ''
while ($true) {
    try {
        if ((Test-Path -LiteralPath $Log) -and ((Get-Item -LiteralPath $Log).Length -gt 5MB)) {
            Move-Item -LiteralPath $Log -Destination ($Log + '.1') -Force
        }
    } catch { }

    # Anything missing: say so once, then keep checking every 10 seconds so
    # the bot comes up by itself as soon as .env is filled in.
    $cfg = Read-DotEnv $EnvFile
    $problem = ''
    if (-not (Test-Path -LiteralPath $EnvFile))  { $problem = ('{0} not found' -f $EnvFile) }
    elseif (-not $cfg['TELEGRAM_BOT_TOKEN'])     { $problem = 'TELEGRAM_BOT_TOKEN is not set in .env' }

    if ($problem) {
        if ($problem -ne $lastProblem) {
            Write-Log ('cannot start: {0}. Checking again every 10s.' -f $problem)
            $lastProblem = $problem
        }
        Start-Sleep -Seconds 10
        continue
    }
    $lastProblem = ''

    Rotate-File $OutFile
    Rotate-File $ErrFile

    $pyArgs = @(('"{0}"' -f $Script))
    Write-Log 'launching: python telegram\foundry_bot.py'
    $started = Get-Date
    $code = -1
    try {
        $proc = Start-Process -FilePath $Python -ArgumentList $pyArgs -WorkingDirectory $Root `
                              -NoNewWindow -Wait -PassThru `
                              -RedirectStandardOutput $OutFile -RedirectStandardError $ErrFile
        $code = $proc.ExitCode
    } catch {
        Write-Log ('failed to start python: {0}' -f $_.Exception.Message)
    }
    $seconds = [int]((Get-Date) - $started).TotalSeconds

    # Only the kind of error that happens before the bot's own log exists
    # (a missing package, a syntax error). Never the bot's messages.
    try {
        if (Test-Path -LiteralPath $ErrFile) {
            foreach ($l in (Get-Content -LiteralPath $ErrFile -Encoding UTF8 | Select-Object -Last 5)) {
                if ($l) { Write-Log ('last output: {0}' -f $l) }
            }
        }
    } catch { }

    Write-Log ('bot exited (code {0}) after {1}s; restarting in {2}s' -f $code, $seconds, $RestartSeconds)
    Start-Sleep -Seconds $RestartSeconds
}
