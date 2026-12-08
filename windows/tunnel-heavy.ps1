# Foundry SSH tunnel to the HEAVY instance (native Windows, no WSL).
#
# Forwards 127.0.0.1:8000 on this machine to 127.0.0.1:8000 on the heavy
# Vast instance, in an endless loop: when ssh exits for any reason (instance
# stopped, network drop, wrong address) it waits 10 seconds and connects
# again. Same behaviour as windows\tunnel.ps1, which serves the A6000 pool.
#
# Normally run by the "FoundryTunnelHeavy" scheduled task (install.ps1
# registers it when HEAVY_ID is set in .env).
# To run it by hand in a console for debugging:
#   powershell -ExecutionPolicy Bypass -File C:\foundry\windows\tunnel-heavy.ps1
#
# All values come from C:\foundry\.env, which is re-read before every
# connection attempt. The Telegram bot writes HEAVY_SSH_HOST and
# HEAVY_SSH_PORT there on "/start heavy", so the tunnel follows the instance
# when its address changes. After editing .env by hand, the next reconnect
# uses the new values (or restart the FoundryTunnelHeavy task to force it).
#
#   HEAVY_SSH_HOST    SSH host or IP of the heavy instance      (required)
#   HEAVY_SSH_PORT    its SSH port                              (required)
#   HEAVY_SSH_USER    SSH user                                  (default root)
#   HEAVY_SSH_KEY     private key, no passphrase                (default VAST_SSH_KEY,
#                                                                then C:\foundry\keys\vast_key)
#   HEAVY_PORT        port of the model server on the instance  (default 8000)
#   HEAVY_LOCAL_PORT  port on this machine                      (default 8000)
#
# While the heavy instance is stopped the connection attempts simply fail
# and are repeated; that is normal and costs nothing.
#
# Log: C:\foundry\logs\tunnel-heavy.log
#
# This file is plain ASCII on purpose (Windows PowerShell 5.1 compatibility).

$ErrorActionPreference = 'Continue'

$Root    = Split-Path -Parent $PSScriptRoot
$EnvFile = Join-Path $Root '.env'
$LogDir  = Join-Path $Root 'logs'
$Log     = Join-Path $LogDir 'tunnel-heavy.log'
$ErrFile = Join-Path $LogDir 'tunnel-heavy-ssh.err'
$KeysDir = Join-Path $Root 'keys'
$ReconnectSeconds = 10

if (-not (Test-Path -LiteralPath $LogDir)) {
    New-Item -ItemType Directory -Path $LogDir -Force | Out-Null
}

function Write-Log {
    param([string]$Message)
    $line = '{0} [tunnel-heavy] {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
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

function Find-Ssh {
    $cmd = Get-Command ssh.exe -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    foreach ($p in @(
            (Join-Path $env:SystemRoot 'System32\OpenSSH\ssh.exe'),
            (Join-Path $env:ProgramFiles 'OpenSSH\ssh.exe'),
            (Join-Path $env:ProgramFiles 'Git\usr\bin\ssh.exe'))) {
        if (Test-Path -LiteralPath $p) { return $p }
    }
    return $null
}

function Rotate-Log {
    # Keep tunnel-heavy.log from growing without bound: one previous generation.
    try {
        if ((Test-Path -LiteralPath $Log) -and ((Get-Item -LiteralPath $Log).Length -gt 5MB)) {
            Move-Item -LiteralPath $Log -Destination ($Log + '.1') -Force
        }
    } catch { }
}

Write-Log ('starting (pid {0}, root {1})' -f $PID, $Root)
$lastProblem = ''

while ($true) {
    Rotate-Log

    $cfg  = Read-DotEnv $EnvFile
    $ip   = $cfg['HEAVY_SSH_HOST']
    $port = $cfg['HEAVY_SSH_PORT']
    $user = $cfg['HEAVY_SSH_USER']
    $key  = $cfg['HEAVY_SSH_KEY']
    $remotePort = $cfg['HEAVY_PORT']
    $localPort  = $cfg['HEAVY_LOCAL_PORT']
    if (-not $user) { $user = 'root' }
    if (-not $key)  { $key = $cfg['VAST_SSH_KEY'] }
    if (-not $key)  { $key = Join-Path $KeysDir 'vast_key' }
    if (-not $remotePort) { $remotePort = '8000' }
    if (-not $localPort)  { $localPort = '8000' }
    $ssh = Find-Ssh

    # Anything missing: say so once, then keep checking every 10 seconds so the
    # tunnel comes up by itself as soon as .env / the key are in place.
    $problem = ''
    if (-not (Test-Path -LiteralPath $EnvFile)) { $problem = ('{0} not found' -f $EnvFile) }
    elseif (-not $ip)   { $problem = 'HEAVY_SSH_HOST is not set in .env (the bot fills it in on "/start heavy")' }
    elseif (-not $port) { $problem = 'HEAVY_SSH_PORT is not set in .env (the bot fills it in on "/start heavy")' }
    elseif ($port -notmatch '^[0-9]+$') { $problem = ('HEAVY_SSH_PORT is not a number: {0}' -f $port) }
    elseif ($remotePort -notmatch '^[0-9]+$') { $problem = ('HEAVY_PORT is not a number: {0}' -f $remotePort) }
    elseif ($localPort -notmatch '^[0-9]+$') { $problem = ('HEAVY_LOCAL_PORT is not a number: {0}' -f $localPort) }
    elseif (-not (Test-Path -LiteralPath $key)) { $problem = ('SSH key not found: {0}' -f $key) }
    elseif (-not $ssh)  { $problem = 'ssh.exe not found (install the Windows feature "OpenSSH Client")' }

    if ($problem) {
        if ($problem -ne $lastProblem) {
            Write-Log ('cannot connect: {0}. Checking again every {1}s.' -f $problem, $ReconnectSeconds)
            $lastProblem = $problem
        }
        Start-Sleep -Seconds $ReconnectSeconds
        continue
    }
    $lastProblem = ''

    $knownHosts = Join-Path $KeysDir 'known_hosts'
    $sshArgs = @(
        '-N',
        # Loopback on both ends: nothing is reachable from outside this machine.
        # (install.ps1 and uninstall.ps1 recognise this tunnel's ssh.exe by the
        # "-L 127.0.0.1:" form; keep it.)
        '-L', ('127.0.0.1:{0}:127.0.0.1:{1}' -f $localPort, $remotePort),
        '-o', 'ServerAliveInterval=30',
        '-o', 'ServerAliveCountMax=3',
        '-o', 'ExitOnForwardFailure=yes',
        '-o', 'StrictHostKeyChecking=accept-new',
        # Additions for unattended use: never prompt (a hidden task cannot
        # answer), give up on a dead address quickly, use only our key, and
        # keep host keys in one known place regardless of which account runs.
        '-o', 'BatchMode=yes',
        '-o', 'ConnectTimeout=15',
        '-o', 'IdentitiesOnly=yes',
        '-o', ('"UserKnownHostsFile={0}"' -f $knownHosts),
        '-i', ('"{0}"' -f $key),
        '-p', $port,
        ('{0}@{1}' -f $user, $ip)
    )

    Write-Log ('connecting to {0}@{1} port {2} (localhost:{3} -> instance port {4})' -f $user, $ip, $port, $localPort, $remotePort)
    $started = Get-Date
    $code = -1
    try {
        $proc = Start-Process -FilePath $ssh -ArgumentList $sshArgs -NoNewWindow -Wait -PassThru `
                              -RedirectStandardError $ErrFile
        $code = $proc.ExitCode
    } catch {
        Write-Log ('failed to start ssh: {0}' -f $_.Exception.Message)
    }
    $seconds = [int]((Get-Date) - $started).TotalSeconds

    # ssh -N is silent while healthy; whatever it wrote explains the exit.
    try {
        if (Test-Path -LiteralPath $ErrFile) {
            foreach ($l in (Get-Content -LiteralPath $ErrFile | Select-Object -Last 10)) {
                if ($l) { Write-Log ('ssh: {0}' -f $l) }
            }
        }
    } catch { }

    Write-Log ('ssh exited (code {0}) after {1}s; reconnecting in {2}s' -f $code, $seconds, $ReconnectSeconds)
    Start-Sleep -Seconds $ReconnectSeconds
}
