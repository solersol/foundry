# Foundry uninstaller for native Windows.
#
# Run from an ELEVATED PowerShell ("Run as administrator"):
#
#   powershell -ExecutionPolicy Bypass -File C:\foundry\windows\uninstall.ps1
#
# Removes the scheduled tasks (FoundryTunnel, FoundryLiteLLM, FoundryBot if
# the Telegram bot was installed, FoundryTunnelHeavy if the heavy tier was)
# and stops the tunnels, the proxy and the bot.
#
# Kept on purpose: .env, keys\, logs\ and the venvs. Add switches to remove more:
#   -RemoveVenv   also delete C:\foundry\.venv and C:\foundry\.venv-bot
#   -RemoveLogs   also delete C:\foundry\logs
#
# It never touches .env or your SSH key, and it does NOT stop any Vast
# instance: a running pod or heavy instance keeps running (and stops itself
# when idle).
#
# Safe to re-run. This file is plain ASCII on purpose (PowerShell 5.1).

[CmdletBinding()]
param(
    [switch]$RemoveVenv,
    [switch]$RemoveLogs
)

$ErrorActionPreference = 'Stop'

$Root   = Split-Path -Parent $PSScriptRoot
$Venv   = Join-Path $Root '.venv'
$BotVenv = Join-Path $Root '.venv-bot'
$LogDir = Join-Path $Root 'logs'
$TaskNames = @('FoundryTunnel', 'FoundryTunnelHeavy', 'FoundryLiteLLM', 'FoundryBot')

function Say  { param([string]$m) Write-Host ('[uninstall] ' + $m) }
function Fail { param([string]$m) Write-Host ('[uninstall] ERROR: ' + $m) -ForegroundColor Red; exit 1 }

$identity  = [System.Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object System.Security.Principal.WindowsPrincipal($identity)
if (-not $principal.IsInRole([System.Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Fail 'not elevated. Right-click PowerShell -> "Run as administrator", then run this again.'
}

# ---- scheduled tasks ------------------------------------------------------------
foreach ($name in $TaskNames) {
    if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {
        Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
        Unregister-ScheduledTask -TaskName $name -Confirm:$false
        Say ('removed scheduled task {0}' -f $name)
    } else {
        Say ('scheduled task {0} not present' -f $name)
    }
}

# ---- leftover processes ------------------------------------------------------------
# The launcher scripts, the tunnel's ssh.exe, and anything running out of
# our venvs (the proxy, the Telegram bot).
# The heavy tunnel's ssh.exe is the one started with "-L 127.0.0.1:..." and
# our known_hosts file; other ssh tunnels on this box are left alone.
$ownHosts = (Join-Path (Join-Path $Root 'keys') 'known_hosts').ToLower()
$venvPrefix = ($Venv.TrimEnd('\') + '\').ToLower()
$botPrefix  = ($BotVenv.TrimEnd('\') + '\').ToLower()
$stopped = 0
foreach ($p in (Get-CimInstance Win32_Process -ErrorAction SilentlyContinue)) {
    if ($p.ProcessId -eq $PID) { continue }
    $cl  = [string]$p.CommandLine
    $exe = ([string]$p.ExecutablePath).ToLower()
    $kill = $false
    if ($p.Name -eq 'powershell.exe' -and ($cl -like '*windows\tunnel.ps1*' -or $cl -like '*windows\tunnel-heavy.ps1*' -or $cl -like '*windows\start-litellm.ps1*' -or $cl -like '*windows\start-bot.ps1*')) { $kill = $true }
    if ($p.Name -eq 'ssh.exe' -and $cl -like '*8001:127.0.0.1:8001*') { $kill = $true }
    if ($p.Name -eq 'ssh.exe' -and $cl -like '*-L 127.0.0.1:*:127.0.0.1:*' -and $cl.ToLower().Contains($ownHosts)) { $kill = $true }
    if ($exe -and ($exe.StartsWith($venvPrefix) -or $exe.StartsWith($botPrefix))) { $kill = $true }
    if ($kill) {
        try {
            Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop
            $stopped++
        } catch { }
    }
}
Say ('stopped {0} leftover process(es)' -f $stopped)

# ---- optional removals ----------------------------------------------------------------
if ($RemoveVenv) {
    Start-Sleep -Seconds 2
    foreach ($v in @($Venv, $BotVenv)) {
        if (Test-Path -LiteralPath $v) {
            Remove-Item -LiteralPath $v -Recurse -Force
            Say ('deleted {0}' -f $v)
        }
    }
}
if ($RemoveLogs) {
    if (Test-Path -LiteralPath $LogDir) {
        Remove-Item -LiteralPath $LogDir -Recurse -Force
        Say ('deleted {0}' -f $LogDir)
    }
}

Write-Host ''
Say 'done. Kept: .env, keys\ (your SSH key)'
if (-not $RemoveVenv) { Say 'kept: .venv and .venv-bot (use -RemoveVenv to delete them)' }
Say 'No Vast instance was touched. Stop them in the Vast console if you are finished with them.'
