# Foundry LiteLLM proxy launcher (native Windows, no WSL).
#
# Activates the venv at C:\foundry\.venv and runs
#   litellm --config C:\foundry\windows\config.yaml --host 127.0.0.1 --port 4000
# giving your tools one OpenAI-compatible endpoint: http://localhost:4000/v1
#
# Normally run by the "FoundryLiteLLM" scheduled task (see install.ps1).
# To run it by hand in a console for debugging:
#   powershell -ExecutionPolicy Bypass -File C:\foundry\windows\start-litellm.ps1
#
# Secrets are read from C:\foundry\.env at start and passed to the proxy as
# environment variables (config.yaml refers to them as os.environ/NAME):
#   POD_KEY, LITELLM_MASTER_KEY, and HEAVY_KEY if set.
#
# If the proxy exits it is started again after 5 seconds. .env and
# config.yaml are re-read on every start, so to apply a change:
#   Stop-ScheduledTask FoundryLiteLLM; Start-ScheduledTask FoundryLiteLLM
#
# Logs: C:\foundry\logs\litellm.log        (this launcher)
#       C:\foundry\logs\litellm.err.log    (proxy log; uvicorn writes here)
#       C:\foundry\logs\litellm.out.log    (proxy console output)
#
# This file is plain ASCII on purpose (Windows PowerShell 5.1 compatibility).

$ErrorActionPreference = 'Continue'

$Root    = Split-Path -Parent $PSScriptRoot
$EnvFile = Join-Path $Root '.env'
$Venv    = Join-Path $Root '.venv'
$Config  = Join-Path $PSScriptRoot 'config.yaml'
$LogDir  = Join-Path $Root 'logs'
$Log     = Join-Path $LogDir 'litellm.log'
$OutFile = Join-Path $LogDir 'litellm.out.log'
$ErrFile = Join-Path $LogDir 'litellm.err.log'
$RestartSeconds = 5

if (-not (Test-Path -LiteralPath $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}

function Write-Log {
    param([string]$Message)
    $line = '{0} [litellm] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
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

# ---- activate the venv --------------------------------------------------------
$activate = Join-Path $Venv 'Scripts\Activate.ps1'
$litellm  = Join-Path $Venv 'Scripts\litellm.exe'
if (-not (Test-Path -LiteralPath $activate) -or -not (Test-Path -LiteralPath $litellm)) {
    Write-Log ('venv or litellm missing under {0}. Run windows\install.ps1.' -f $Venv)
    exit 1
}
. $activate

# Python on Windows defaults to a legacy code page when output is redirected;
# LiteLLM prints non-ASCII characters at startup and would crash without this.
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
# Use the model table bundled with the package instead of fetching it from
# the internet at startup.
$env:LITELLM_LOCAL_MODEL_COST_MAP = 'True'

$lastProblem = ''
while ($true) {
    try {
        if ((Test-Path -LiteralPath $Log) -and ((Get-Item -LiteralPath $Log).Length -gt 5MB)) {
            Move-Item -LiteralPath $Log -Destination ($Log + '.1') -Force
        }
    } catch { }

    $cfg = Read-DotEnv $EnvFile
    $problem = ''
    if (-not (Test-Path -LiteralPath $EnvFile))       { $problem = ('{0} not found' -f $EnvFile) }
    elseif (-not (Test-Path -LiteralPath $Config))    { $problem = ('{0} not found' -f $Config) }
    elseif (-not $cfg['POD_KEY'])                     { $problem = 'POD_KEY is not set in .env' }
    elseif (-not $cfg['LITELLM_MASTER_KEY'])          { $problem = 'LITELLM_MASTER_KEY is not set in .env' }
    elseif (-not $cfg['LITELLM_MASTER_KEY'].StartsWith('sk-')) { $problem = 'LITELLM_MASTER_KEY must start with sk-' }

    if ($problem) {
        if ($problem -ne $lastProblem) {
            Write-Log ('cannot start: {0}. Checking again every 10s.' -f $problem)
            $lastProblem = $problem
        }
        Start-Sleep -Seconds 10
        continue
    }
    $lastProblem = ''

    $env:POD_KEY = $cfg['POD_KEY']
    $env:LITELLM_MASTER_KEY = $cfg['LITELLM_MASTER_KEY']
    if ($cfg['HEAVY_KEY']) { $env:HEAVY_KEY = $cfg['HEAVY_KEY'] }

    Rotate-File $OutFile
    Rotate-File $ErrFile

    $llArgs = @('--config', ('"{0}"' -f $Config), '--host', '127.0.0.1', '--port', '4000')
    Write-Log 'launching: litellm --config windows\config.yaml --host 127.0.0.1 --port 4000'
    $started = Get-Date
    $code = -1
    try {
        $proc = Start-Process -FilePath $litellm -ArgumentList $llArgs -WorkingDirectory $Root `
                              -NoNewWindow -Wait -PassThru `
                              -RedirectStandardOutput $OutFile -RedirectStandardError $ErrFile
        $code = $proc.ExitCode
    } catch {
        Write-Log ('failed to start litellm: {0}' -f $_.Exception.Message)
    }
    $seconds = [int]((Get-Date) - $started).TotalSeconds

    try {
        if (Test-Path -LiteralPath $ErrFile) {
            foreach ($l in (Get-Content -LiteralPath $ErrFile -Encoding UTF8 | Select-Object -Last 5)) {
                if ($l) { Write-Log ('last output: {0}' -f $l) }
            }
        }
    } catch { }

    Write-Log ('litellm exited (code {0}) after {1}s; restarting in {2}s' -f $code, $seconds, $RestartSeconds)
    Start-Sleep -Seconds $RestartSeconds
}
