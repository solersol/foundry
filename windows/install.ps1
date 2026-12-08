# Foundry installer for native Windows (Windows Server 2019 / Windows 10+).
#
# Run from an ELEVATED PowerShell ("Run as administrator"), logged in as the
# account that should own the background tasks:
#
#   powershell -ExecutionPolicy Bypass -File C:\foundry\windows\install.ps1
#
# What it does (safe to re-run; re-run it after pulling a new version):
#   1. checks prerequisites: admin rights, OpenSSH client, .env, and that
#      `python` on PATH exists and is 3.10 or newer
#   2. creates the venv:  python -m venv C:\foundry\.venv   (whatever
#      `python` resolves to; nothing is pinned to a specific install path)
#   3. pip installs litellm[proxy] into it
#   4. locks down .env and the SSH key so only you/SYSTEM/Administrators can read them
#   5. registers two scheduled tasks:
#        FoundryTunnel   -> windows\tunnel.ps1         (SSH tunnel to the pod)
#        FoundryLiteLLM  -> windows\start-litellm.ps1  (proxy on localhost:4000)
#      each: runs at startup, whether the user is logged on or not, hidden,
#      restarted on failure
#   6. starts both and checks that the proxy answers
#
# Optional Telegram bot: when TELEGRAM_BOT_TOKEN is set in .env, it also
# creates a second venv (C:\foundry\.venv-bot, so the bot's packages can never
# disturb the proxy), installs telegram\requirements.txt into it, and
# registers a third task with the same settings:
#        FoundryBot      -> windows\start-bot.ps1      (telegram\foundry_bot.py)
# When the token is not set, a FoundryBot task from an earlier run is removed.
# A problem installing the bot is reported as a warning and never blocks the
# tunnel or the proxy. See telegram\README.md.
#
# Optional heavy tier: when HEAVY_ID is set in .env, it also registers, with
# the same settings:
#        FoundryTunnelHeavy -> windows\tunnel-heavy.ps1  (SSH tunnel to the heavy instance)
# When HEAVY_ID is not set, a FoundryTunnelHeavy task from an earlier run is
# removed. See heavy\README.md.
#
# Options:
#   -PromptForPassword   store your Windows password with the tasks (classic
#                        "Run whether user is logged on or not"). Default is
#                        the same setting with "Do not store password" (S4U),
#                        which needs no password. Use this switch only if the
#                        tasks fail to start at boot on a domain-joined box.
#   -Upgrade             upgrade litellm to the newest (or pinned) version, and the
#                        Telegram bot's packages if the bot is enabled
#   -SkipStart           register the tasks but do not start them now
#
# This file is plain ASCII on purpose (Windows PowerShell 5.1 compatibility).

[CmdletBinding()]
param(
    [switch]$PromptForPassword,
    [switch]$Upgrade,
    [switch]$SkipStart
)

$ErrorActionPreference = 'Stop'

$Root    = Split-Path -Parent $PSScriptRoot
$EnvFile = Join-Path $Root '.env'
$Venv    = Join-Path $Root '.venv'
$KeysDir = Join-Path $Root 'keys'
$LogDir  = Join-Path $Root 'logs'
$Tasks   = @(
    @{ Name = 'FoundryTunnel';  Script = (Join-Path $PSScriptRoot 'tunnel.ps1');
       Description = 'Foundry: SSH tunnel localhost:8001-8003 -> Vast pod (windows\tunnel.ps1)' },
    @{ Name = 'FoundryLiteLLM'; Script = (Join-Path $PSScriptRoot 'start-litellm.ps1');
       Description = 'Foundry: LiteLLM proxy on http://127.0.0.1:4000/v1 (windows\start-litellm.ps1)' }
)
# Optional third task; added to $Tasks further down when the bot is enabled.
$BotTask = @{ Name = 'FoundryBot'; Script = (Join-Path $PSScriptRoot 'start-bot.ps1');
              Description = 'Foundry: Telegram control bot, outbound long polling only (windows\start-bot.ps1)' }
# Optional heavy tunnel; added to $Tasks further down when HEAVY_ID is set.
$HeavyTask = @{ Name = 'FoundryTunnelHeavy'; Script = (Join-Path $PSScriptRoot 'tunnel-heavy.ps1');
                Description = 'Foundry: SSH tunnel localhost:8000 -> heavy Vast instance (windows\tunnel-heavy.ps1)' }
$BotVenv = Join-Path $Root '.venv-bot'
$BotRequirements = Join-Path $Root 'telegram\requirements.txt'

function Say  { param([string]$m) Write-Host ('[install] ' + $m) }
function Warn { param([string]$m) Write-Host ('[install] WARNING: ' + $m) -ForegroundColor Yellow }
function Fail { param([string]$m) Write-Host ('[install] ERROR: ' + $m) -ForegroundColor Red; exit 1 }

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

function Invoke-Quiet {
    # Run a native command whose stderr we discard, without Windows
    # PowerShell turning that stderr into a terminating error.
    param([scriptblock]$Block)
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { & $Block } catch { } finally { $ErrorActionPreference = $old }
}

function Get-PythonVersion {
    # Returns e.g. "3.12.10" for the given python executable, or $null if it
    # cannot be run (not installed, or the Microsoft Store placeholder).
    # (The Python snippet uses single quotes only: Windows PowerShell 5.1 does
    # not escape embedded double quotes when calling a native program.)
    param([string]$Exe)
    $v = Invoke-Quiet { & $Exe -c "import sys; print('%d.%d.%d' % sys.version_info[:3])" 2>$null }
    if (-not $v) { return $null }
    $text = ([string]($v | Select-Object -Last 1)).Trim()
    if ($text -match '^[0-9]+\.[0-9]+\.[0-9]+$') { return $text }
    return $null
}

function Test-PythonVersionOk {
    # True for 3.10 and newer.
    param([string]$Version)
    if (-not $Version) { return $false }
    $parts = $Version.Split('.')
    $major = [int]$parts[0]
    $minor = [int]$parts[1]
    return (($major -gt 3) -or ($major -eq 3 -and $minor -ge 10))
}

function Protect-File {
    # Remove inherited permissions; allow only the task owner, SYSTEM and
    # Administrators. Windows OpenSSH refuses a private key that other
    # accounts can read.
    param([string]$Path, [string]$User, [string]$UserRights)
    $grantUser = '{0}:({1})' -f $User, $UserRights
    & icacls.exe $Path /inheritance:r /grant:r $grantUser '*S-1-5-18:(F)' '*S-1-5-32-544:(F)' | Out-Null
    if ($LASTEXITCODE -ne 0) { Warn ('could not restrict permissions on {0}' -f $Path) }
}

function Stop-FoundryProcesses {
    # Stop anything a previous run left behind: the launcher scripts, the
    # tunnels' ssh.exe, and whatever runs out of our two venvs (proxy, bot).
    # The heavy tunnel's ssh.exe is the one started with "-L 127.0.0.1:..."
    # and our known_hosts file; other ssh tunnels on this box are left alone.
    $ownHosts = (Join-Path $KeysDir 'known_hosts').ToLower()
    $venvPrefix = ($Venv.TrimEnd('\') + '\').ToLower()
    $botPrefix  = ($BotVenv.TrimEnd('\') + '\').ToLower()
    foreach ($p in (Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)) {
        $cl = [string]$p.CommandLine
        $exe = ([string]$p.ExecutablePath).ToLower()
        $kill = $false
        if ($p.ProcessId -eq $PID) { continue }
        if ($p.Name -eq 'powershell.exe' -and ($cl -like '*windows\tunnel.ps1*' -or $cl -like '*windows\tunnel-heavy.ps1*' -or $cl -like '*windows\start-litellm.ps1*' -or $cl -like '*windows\start-bot.ps1*')) { $kill = $true }
        if ($p.Name -eq 'ssh.exe' -and $cl -like '*8001:127.0.0.1:8001*') { $kill = $true }
        if ($p.Name -eq 'ssh.exe' -and $cl -like '*-L 127.0.0.1:*:127.0.0.1:*' -and $cl.ToLower().Contains($ownHosts)) { $kill = $true }
        if ($exe -and ($exe.StartsWith($venvPrefix) -or $exe.StartsWith($botPrefix))) { $kill = $true }
        if ($kill) {
            try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop } catch { }
        }
    }
}

# ---- 1. prerequisites ---------------------------------------------------------
$identity  = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object System.Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Fail 'not elevated. Right-click PowerShell -> "Run as administrator", then run this again.'
}
$User = $identity.Name
Say ('installing for account {0}, root {1}' -f $User, $Root)

if ($Root -match '\s') {
    Fail ('the install path contains a space ({0}). Clone the repo to C:\foundry instead.' -f $Root)
}

$ssh = Get-Command ssh.exe -ErrorAction SilentlyContinue
if (-not $ssh) {
    $sysSsh = Join-Path $env:SystemRoot 'System32\OpenSSH\ssh.exe'
    if (-not (Test-Path -LiteralPath $sysSsh)) {
        Fail 'OpenSSH client (ssh.exe) not found. Install it, then re-run:  Add-WindowsCapability -Online -Name OpenSSH.Client~~~~0.0.1.0'
    }
}

if (-not (Test-Path -LiteralPath $EnvFile)) {
    Fail ('{0} not found. Create it:  Copy-Item {1}\.env.example {1}\.env   then fill in the placeholders.' -f $EnvFile, $Root)
}
$cfg = Read-DotEnv $EnvFile
$missing = @()
foreach ($k in @('POD_KEY', 'LITELLM_MASTER_KEY')) {
    if (-not $cfg[$k]) { $missing += $k }
}
if ($missing.Count -gt 0) {
    Fail ('still unset in .env: {0}. Fill them in (see .env.example), then re-run.' -f ($missing -join ', '))
}
if (-not $cfg['LITELLM_MASTER_KEY'].StartsWith('sk-')) {
    Fail 'LITELLM_MASTER_KEY must start with "sk-" (LiteLLM requirement).'
}
$tunnelReady = $true
foreach ($k in @('VAST_SSH_IP', 'VAST_SSH_PORT')) {
    if (-not $cfg[$k]) {
        Warn ('{0} is not set in .env yet. The tunnel task will wait until it is (no reinstall needed).' -f $k)
        $tunnelReady = $false
    }
}

# Heavy tier (optional): its tunnel task is installed only when HEAVY_ID is set.
$heavyEnabled = [bool]$cfg['HEAVY_ID']
if ($heavyEnabled) {
    if ($cfg['HEAVY_ID'] -notmatch '^[0-9]+$') {
        Warn 'HEAVY_ID in .env is not a number (a Vast instance id). The bot cannot start or stop the heavy instance until it is.'
    }
    if (-not $cfg['HEAVY_SSH_HOST'] -or -not $cfg['HEAVY_SSH_PORT']) {
        Warn 'HEAVY_SSH_HOST / HEAVY_SSH_PORT are not set in .env yet. The heavy tunnel waits until they are; the Telegram bot fills them in on "/start heavy".'
    }
    $heavyLocal = $cfg['HEAVY_LOCAL_PORT']
    if (-not $heavyLocal) { $heavyLocal = '8000' }
    if (@('4000', '8001', '8002', '8003') -contains $heavyLocal) {
        Warn ('HEAVY_LOCAL_PORT={0} is already used by the proxy or the pool tunnel. Choose another port (default 8000).' -f $heavyLocal)
    }
    if (-not (Test-Path -LiteralPath $HeavyTask.Script)) {
        Warn ('{0} is missing; skipping the heavy tunnel.' -f $HeavyTask.Script)
        $heavyEnabled = $false
    }
}

# Telegram bot (optional): installed only when TELEGRAM_BOT_TOKEN is set.
$botEnabled = [bool]$cfg['TELEGRAM_BOT_TOKEN']
if ($botEnabled) {
    # One chat id, or several separated by commas (spaces around a comma are fine).
    if ($cfg['TELEGRAM_CHAT_ID'] -and ($cfg['TELEGRAM_CHAT_ID'] -notmatch '^\s*-?[0-9]+(\s*,\s*-?[0-9]+)*\s*,?\s*$')) {
        Warn 'TELEGRAM_CHAT_ID in .env must be a chat id (a number), or several separated by commas. An entry that is not a number lets nobody in (telegram\README.md, step 2).'
    }
    if (-not $cfg['TELEGRAM_CHAT_ID']) {
        Warn 'TELEGRAM_CHAT_ID is not set in .env yet. The bot will answer nobody; it logs the id of whoever messages it (telegram\README.md, step 2).'
    }
    if (-not $cfg['VAST_API_KEY']) {
        Warn 'VAST_API_KEY is not set in .env. The bot needs it to see and start/stop instances.'
    }
    if (-not $cfg['VAST_ID'] -and -not $cfg['VAST_POOL']) {
        Warn 'Neither VAST_ID nor VAST_POOL is set in .env. The bot has no instance to control.'
    }
    if (-not (Test-Path -LiteralPath $BotRequirements)) {
        Warn ('{0} is missing; skipping the Telegram bot.' -f $BotRequirements)
        $botEnabled = $false
    }
}

# Python preflight: plain `python` from PATH, 3.10 or newer.
$pythonCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pythonCmd) {
    Fail 'python was not found on PATH. Install Python 3.10 or newer (tick "Add python.exe to PATH"), open a NEW PowerShell window, then re-run.'
}
$pythonVersion = Get-PythonVersion 'python'
if (-not $pythonVersion) {
    Fail ('python is on PATH ({0}) but does not run. If this is the Microsoft Store placeholder, install real Python 3.10 or newer and re-run.' -f $pythonCmd.Source)
}
if (-not (Test-PythonVersionOk $pythonVersion)) {
    Fail ('python on PATH is {0} ({1}); 3.10 or newer is required. Install a newer Python, make sure it comes first on PATH, then re-run.' -f $pythonVersion, $pythonCmd.Source)
}
Say ('python {0} ({1})' -f $pythonVersion, $pythonCmd.Source)

# Reuse an existing venv only if it still runs and is itself 3.10+.
$venvPy = Join-Path $Venv 'Scripts\python.exe'
$venvOk = $false
if (Test-Path -LiteralPath $venvPy) {
    $venvVersion = Get-PythonVersion $venvPy
    if (Test-PythonVersionOk $venvVersion) { $venvOk = $true }
}

# ---- stop anything from a previous install before touching files -----------------
foreach ($t in $Tasks) {
    if (Get-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue
    }
}
foreach ($t in @($BotTask, $HeavyTask)) {
    if (Get-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue
    }
}
Stop-FoundryProcesses

# ---- 2. venv --------------------------------------------------------------------
if (-not $venvOk) {
    if (Test-Path -LiteralPath $Venv) {
        Say 'existing .venv does not run (or is older than Python 3.10); recreating it'
        Remove-Item -LiteralPath $Venv -Recurse -Force
    }
    Say ('creating venv: python -m venv {0}' -f $Venv)
    & python -m venv $Venv
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPy)) { Fail 'python -m venv failed' }
    & $venvPy -m pip install --quiet --upgrade pip
    if ($LASTEXITCODE -ne 0) { Fail 'upgrading pip failed (is the internet reachable from this box?)' }
} else {
    Say ('venv already present at {0} (Python {1})' -f $Venv, $venvVersion)
}

# ---- 3. litellm[proxy] -----------------------------------------------------------
$spec = 'litellm[proxy]'
$pin  = $cfg['LITELLM_VERSION']
if ($pin) { $spec = 'litellm[proxy]=={0}' -f $pin }
$litellmExe = Join-Path $Venv 'Scripts\litellm.exe'
$have = Invoke-Quiet { & $venvPy -c "from importlib.metadata import version; print(version('litellm'))" 2>$null }
if ($have) { $have = ([string]($have | Select-Object -Last 1)).Trim() }

$needInstall = $false
if (-not $have -or -not (Test-Path -LiteralPath $litellmExe)) { $needInstall = $true }
if ($Upgrade) { $needInstall = $true }
if ($pin -and $have -and ($have -ne $pin)) { $needInstall = $true }

if ($needInstall) {
    Say ('pip install {0}  (several minutes the first time)' -f $spec)
    if ($Upgrade) {
        & $venvPy -m pip install --upgrade $spec
    } else {
        & $venvPy -m pip install $spec
    }
    if ($LASTEXITCODE -ne 0) { Fail 'pip install failed; see the output above' }
} else {
    Say ('litellm {0} already installed (use -Upgrade to update)' -f $have)
}
if (-not (Test-Path -LiteralPath $litellmExe)) { Fail ('litellm.exe missing from {0}\Scripts after install' -f $Venv) }

# ---- 3b. Telegram bot (optional): its own venv ---------------------------------------
# Separate from .venv on purpose: python-telegram-bot and litellm want
# different versions of the same HTTP library. Nothing here may stop the
# install: on any problem, warn and carry on without the bot.
if ($botEnabled) {
    $botPy = Join-Path $BotVenv 'Scripts\python.exe'
    $botVenvOk = $false
    if (Test-Path -LiteralPath $botPy) {
        if (Test-PythonVersionOk (Get-PythonVersion $botPy)) { $botVenvOk = $true }
    }
    if (-not $botVenvOk) {
        if (Test-Path -LiteralPath $BotVenv) { Remove-Item -LiteralPath $BotVenv -Recurse -Force }
        Say ('creating bot venv: python -m venv {0}' -f $BotVenv)
        & python -m venv $BotVenv
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $botPy)) {
            Warn 'python -m venv failed for the bot venv; skipping the Telegram bot.'
            $botEnabled = $false
        } else {
            & $botPy -m pip install --quiet --upgrade pip
        }
    }
}
if ($botEnabled) {
    $haveBot = Invoke-Quiet { & $botPy -c "from importlib.metadata import version; print(version('python-telegram-bot'))" 2>$null }
    if ($haveBot) { $haveBot = ([string]($haveBot | Select-Object -Last 1)).Trim() }
    if (-not $haveBot -or $Upgrade) {
        Say 'pip install -r telegram\requirements.txt  (Telegram bot)'
        if ($Upgrade) {
            & $botPy -m pip install --upgrade -r $BotRequirements
        } else {
            & $botPy -m pip install -r $BotRequirements
        }
        if ($LASTEXITCODE -ne 0) {
            Warn 'pip install for the Telegram bot failed (see the output above); skipping the bot.'
            $botEnabled = $false
        }
    } else {
        Say ('python-telegram-bot {0} already installed (use -Upgrade to update)' -f $haveBot)
    }
}
if ($botEnabled) {
    $Tasks += ,$BotTask
} elseif (Get-ScheduledTask -TaskName $BotTask.Name -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $BotTask.Name -Confirm:$false
    Say 'Telegram bot is not enabled: removed the FoundryBot task'
} else {
    Say 'Telegram bot: not installed (optional; set TELEGRAM_BOT_TOKEN in .env, see telegram\README.md)'
}

# Heavy tunnel (optional).
if ($heavyEnabled) {
    $Tasks += ,$HeavyTask
} elseif (Get-ScheduledTask -TaskName $HeavyTask.Name -ErrorAction SilentlyContinue) {
    Unregister-ScheduledTask -TaskName $HeavyTask.Name -Confirm:$false
    Say 'heavy tier is not enabled: removed the FoundryTunnelHeavy task'
} else {
    Say 'heavy tier: not installed (optional; set HEAVY_ID in .env, see heavy\README.md)'
}

# ---- 4. folders and permissions ---------------------------------------------------
foreach ($d in @($KeysDir, $LogDir)) {
    if (-not (Test-Path -LiteralPath $d)) { New-Item -ItemType Directory -Path $d -Force | Out-Null }
}
Protect-File -Path $EnvFile -User $User -UserRights 'M'

$key = $cfg['VAST_SSH_KEY']
if (-not $key) { $key = Join-Path $KeysDir 'vast_key' }
if (Test-Path -LiteralPath $key) {
    Protect-File -Path $key -User $User -UserRights 'R'
    Say ('SSH key permissions restricted: {0}' -f $key)
} else {
    Warn ('SSH key not found at {0}. Create it (docs\deploy.md, step 3); the tunnel task waits for it.' -f $key)
    $tunnelReady = $false
}
$heavyKey = $cfg['HEAVY_SSH_KEY']
if ($heavyEnabled -and $heavyKey -and ($heavyKey -ne $key)) {
    if (Test-Path -LiteralPath $heavyKey) {
        Protect-File -Path $heavyKey -User $User -UserRights 'R'
        Say ('SSH key permissions restricted: {0}' -f $heavyKey)
    } else {
        Warn ('HEAVY_SSH_KEY not found at {0}; the heavy tunnel waits for it.' -f $heavyKey)
    }
}

# ---- 5. scheduled tasks -------------------------------------------------------------
$psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
$plainPassword = $null
if ($PromptForPassword) {
    $cred = Get-Credential -UserName $User -Message 'Windows password for the Foundry scheduled tasks'
    if (-not $cred) { Fail 'no password entered' }
    $plainPassword = $cred.GetNetworkCredential().Password
}

foreach ($t in $Tasks) {
    $argument = '-NoProfile -NonInteractive -ExecutionPolicy Bypass -WindowStyle Hidden -File "{0}"' -f $t.Script
    $action   = New-ScheduledTaskAction -Execute $psExe -Argument $argument -WorkingDirectory $Root

    # Trigger 1: at system startup.
    # Trigger 2: every 5 minutes, forever. With "do not start a new instance
    # if one is running" this is a no-op while the task is healthy and brings
    # it back within 5 minutes if the launcher itself ever dies.
    $atStartup = New-ScheduledTaskTrigger -AtStartup
    $keepAlive = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(2) `
                     -RepetitionInterval (New-TimeSpan -Minutes 5)

    $settings = New-ScheduledTaskSettingsSet `
                    -Hidden `
                    -StartWhenAvailable `
                    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
                    -MultipleInstances IgnoreNew `
                    -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
                    -ExecutionTimeLimit ([TimeSpan]::Zero)

    if (Get-ScheduledTask -TaskName $t.Name -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $t.Name -Confirm:$false
    }

    if ($plainPassword) {
        Register-ScheduledTask -TaskName $t.Name -Description $t.Description `
            -Action $action -Trigger @($atStartup, $keepAlive) -Settings $settings `
            -User $User -Password $plainPassword -RunLevel Limited | Out-Null
    } else {
        $taskPrincipal = New-ScheduledTaskPrincipal -UserId $User -LogonType S4U -RunLevel Limited
        Register-ScheduledTask -TaskName $t.Name -Description $t.Description `
            -Action $action -Trigger @($atStartup, $keepAlive) -Settings $settings `
            -Principal $taskPrincipal | Out-Null
    }
    Say ('registered scheduled task {0}' -f $t.Name)
}
$plainPassword = $null

# ---- 6. start and verify --------------------------------------------------------------
if ($SkipStart) {
    Say ('tasks registered but not started (-SkipStart). Start them with: ' + (($Tasks | ForEach-Object { 'Start-ScheduledTask ' + $_.Name }) -join '; '))
    exit 0
}

foreach ($t in $Tasks) { Start-ScheduledTask -TaskName $t.Name }
Say 'tasks started; waiting for the proxy (up to 3 minutes on a first start)'

$up = $false
for ($i = 0; $i -lt 90; $i++) {
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 3 -Uri 'http://127.0.0.1:4000/health/liveliness'
        if ($r.StatusCode -eq 200) { $up = $true; break }
    } catch { }
    Start-Sleep -Seconds 2
}

Write-Host ''
if ($up) {
    Write-Host 'LiteLLM proxy : UP at http://localhost:4000/v1' -ForegroundColor Green
    try {
        $headers = @{ Authorization = ('Bearer ' + $cfg['LITELLM_MASTER_KEY']) }
        $models = Invoke-RestMethod -TimeoutSec 10 -Uri 'http://127.0.0.1:4000/v1/models' -Headers $headers
        Write-Host ('models        : ' + (($models.data | ForEach-Object { $_.id }) -join ', '))
    } catch {
        Write-Host ('models        : could not list ({0})' -f $_.Exception.Message)
    }
} else {
    Write-Host 'LiteLLM proxy : NOT RESPONDING after 3 minutes.' -ForegroundColor Red
    Write-Host ('                Look at {0}\litellm.log and {0}\litellm.err.log' -f $LogDir)
}

$tunnelUp = $false
if ($tunnelReady) {
    Start-Sleep -Seconds 3
    try {
        $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 5 -Uri 'http://127.0.0.1:8001/health'
        if ($r.StatusCode -eq 200) { $tunnelUp = $true }
    } catch { }
}
if ($tunnelUp) {
    Write-Host 'tunnel        : UP (pod reachable, brain is healthy)' -ForegroundColor Green
} else {
    Write-Host 'tunnel        : not connected to a healthy pod yet. Normal while the pod is stopped or'
    Write-Host ('                still loading; it retries every 10s. Log: {0}\tunnel.log' -f $LogDir)
}

Write-Host ''
Write-Host 'Tools use     : base URL http://localhost:4000/v1 , API key = LITELLM_MASTER_KEY from .env'
if ($botEnabled -and $cfg['TELEGRAM_CHAT_ID']) {
    Write-Host ('Telegram bot  : task FoundryBot started. Send /status to your bot. Log: {0}\bot.log' -f $LogDir)
} elseif ($botEnabled) {
    Write-Host 'Telegram bot  : task FoundryBot started, but it answers nobody until TELEGRAM_CHAT_ID is set.'
    Write-Host ('                Send the bot any message, then find your id:  Select-String "TELEGRAM_CHAT_ID=" {0}\bot.log' -f $LogDir)
}
if ($heavyEnabled) {
    Write-Host ('Heavy tunnel  : task FoundryTunnelHeavy started; it retries every 10s while the heavy instance is')
    Write-Host ('                stopped. Log: {0}\tunnel-heavy.log' -f $LogDir)
}
Write-Host ('Task Scheduler: taskschd.msc -> View -> Show Hidden Tasks -> ' + (($Tasks | ForEach-Object { $_.Name }) -join ', '))
if (-not $up) { exit 1 }
