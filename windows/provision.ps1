# Foundry: provision a new pool member (a spare Vast.ai instance).
#
#   powershell -ExecutionPolicy Bypass -File C:\foundry\windows\provision.ps1 -Member beta
#
# No administrator rights needed. Takes about an hour, most of it waiting.
#
# What it does (docs\pool.md describes every step and its manual version):
#   - searches Vast offers: 1x RTX A6000, ON-DEMAND, 60 GB disk, reliability
#     above 0.98, on a different host than every existing pool member,
#     cheapest storage first; shows the choice and asks before renting
#   - creates the instance (CUDA devel image, SSH launch mode, labelled with
#     the member name, on-start script that runs pod/start-servers.sh)
#   - copies pod\ and lib\, writes the pod's .env, runs bootstrap.sh
#   - downloads the models named in your model list (MODEL_SPECS_FILE,
#     default C:\foundry\models.txt; git-ignored, never part of the repo)
#   - starts the servers once as a test, then stops the instance
#   - prints the instance id to add to VAST_POOL in C:\foundry\.env
#
# If a step fails after the instance exists, the instance is stopped (not
# destroyed) and the command to continue is printed.
#
# Options:
#   -Member <label>        required: name for the new member, e.g. beta
#   -DryRun                only show which offer would be rented
#   -Yes                   do not ask before renting
#   -InstanceId <id>       continue on an instance that already exists
#   -DiskGB <n>            disk size, default 60 (cannot be grown later)
#   -MaxPricePerHour <n>   skip offers above this price, default 1.00; 0 = no limit
#   -Image <name>          CUDA devel image, default nvidia/cuda:12.4.1-devel-ubuntu22.04
#   -AllowRunningMember    provision even though a pool member is running
#   -SkipVerify            skip the test start of the servers
#   -KeepRunning           leave the new instance running at the end
#   -KeepOnFailure         leave it running if a step fails (for debugging)
#
# The work is done by windows\provision.py (standard-library Python); this
# file only finds a Python and passes the options on.
#
# This file is plain ASCII on purpose (Windows PowerShell 5.1 compatibility).

[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Member,
    [string]$InstanceId = '',
    [switch]$DryRun,
    [switch]$Yes,
    [int]$DiskGB = 60,
    [double]$MaxPricePerHour = 1.0,
    [string]$Image = '',
    [switch]$AllowRunningMember,
    [switch]$SkipVerify,
    [switch]$KeepRunning,
    [switch]$KeepOnFailure
)

$ErrorActionPreference = 'Continue'

$Root   = Split-Path -Parent $PSScriptRoot
$Script = Join-Path $PSScriptRoot 'provision.py'

if (-not (Test-Path -LiteralPath $Script)) {
    Write-Host ('ERROR: {0} is missing.' -f $Script) -ForegroundColor Red
    exit 1
}

# Any Python 3.10+ will do: one of the venvs install.ps1 made, else PATH.
$python = $null
foreach ($candidate in @(
        (Join-Path $Root '.venv-bot\Scripts\python.exe'),
        (Join-Path $Root '.venv\Scripts\python.exe'))) {
    if (Test-Path -LiteralPath $candidate) { $python = $candidate; break }
}
if (-not $python) {
    $cmd = Get-Command python -ErrorAction SilentlyContinue
    if ($cmd) { $python = $cmd.Source }
}
if (-not $python) {
    Write-Host 'ERROR: no Python found. Run windows\install.ps1 first, or install Python 3.10 or newer.' -ForegroundColor Red
    exit 1
}

$invariant = [System.Globalization.CultureInfo]::InvariantCulture
$pyArgs = @($Script, '--member', $Member,
            '--disk', $DiskGB.ToString($invariant),
            '--max-price', $MaxPricePerHour.ToString($invariant))
if ($InstanceId)         { $pyArgs += @('--instance-id', $InstanceId) }
if ($Image)              { $pyArgs += @('--image', $Image) }
if ($DryRun)             { $pyArgs += '--dry-run' }
if ($Yes)                { $pyArgs += '--yes' }
if ($AllowRunningMember) { $pyArgs += '--allow-running-member' }
if ($SkipVerify)         { $pyArgs += '--skip-verify' }
if ($KeepRunning)        { $pyArgs += '--keep-running' }
if ($KeepOnFailure)      { $pyArgs += '--keep-on-failure' }

$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUNBUFFERED = '1'

& $python @pyArgs
exit $LASTEXITCODE
