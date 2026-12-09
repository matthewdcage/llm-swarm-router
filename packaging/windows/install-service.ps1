param(
    [string]$InstallDir = $PSScriptRoot
)

$ErrorActionPreference = "Stop"
$ServiceName = "NetllmAgent"
$NetllmCmd = Join-Path $InstallDir "netllm.cmd"
$Python = Join-Path $InstallDir "python\python.exe"

if (-not (Test-Path $NetllmCmd)) {
    Write-Error "netllm.cmd not found in $InstallDir"
}
if (-not (Test-Path $Python)) {
    Write-Error "bundled python not found at $Python"
}

# Upgrading by unzipping over a pre-0.5.3 install leaves the old venv layout
# behind. Its Scripts\netllm.exe embeds the CI runner's path and cannot run,
# and its Scripts folder was put on PATH ahead of this one, so `netllm` would
# keep resolving to the broken launcher. Remove exactly those old-layout items.
foreach ($stale in @("Scripts", "Lib", "pyvenv.cfg", ".lock", "CACHEDIR.TAG")) {
    $path = Join-Path $InstallDir $stale
    if (Test-Path $path) {
        Remove-Item -Recurse -Force $path
        Write-Host "Removed old venv layout item: $stale"
    }
}

$Existing = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
if ($Existing) {
    Stop-Service -Name $ServiceName -Force -ErrorAction SilentlyContinue
    sc.exe delete $ServiceName | Out-Null
    Start-Sleep -Seconds 2
}

sc.exe create $ServiceName binPath= "`"$Python`" -I -m netllm_cli serve -q" start= auto DisplayName= "netllm Agent"

$OldBinDir = Join-Path $InstallDir "Scripts"
$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
$Entries = @()
if ($UserPath) {
    $Entries = $UserPath.Split(";") | Where-Object { $_ -and ($_.TrimEnd("\") -ne $OldBinDir.TrimEnd("\")) }
}
if (-not ($Entries | Where-Object { $_.TrimEnd("\") -eq $InstallDir.TrimEnd("\") })) {
    $Entries += $InstallDir
    Write-Host "Added $InstallDir to user PATH (open a new terminal for netllm)"
}
[Environment]::SetEnvironmentVariable("Path", ($Entries -join ";"), "User")

Write-Host "Registered $ServiceName — run: netllm start"
