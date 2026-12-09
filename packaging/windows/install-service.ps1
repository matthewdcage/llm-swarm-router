param(
    [string]$InstallDir = $PSScriptRoot
)

$ErrorActionPreference = "Stop"

# The user PATH with InstallDir added and the old venv's Scripts\ removed.
# Pure, so tests/test_windows_install_service.py can call it. The @() is
# load-bearing: a pipeline that yields one item returns a bare string, and `+=`
# would then glue InstallDir onto it with no ";". A default Windows user PATH
# has exactly one entry.
function Get-UpdatedUserPath([string]$UserPath, [string]$InstallDir) {
    $Target = $InstallDir.TrimEnd("\")
    $Entries = @($UserPath.Split(";") | Where-Object { $_ -and ($_.TrimEnd("\") -ne "$Target\Scripts") })
    if (-not ($Entries | Where-Object { $_.TrimEnd("\") -eq $Target })) {
        $Entries += $InstallDir
    }
    $Entries -join ";"
}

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
# keep resolving to the broken launcher. Remove exactly those old-layout items,
# and only when pyvenv.cfg says the old venv really is here: Scripts\ and Lib\
# are common names to delete on a guess.
if (Test-Path (Join-Path $InstallDir "pyvenv.cfg")) {
    foreach ($stale in @("Scripts", "Lib", "pyvenv.cfg", ".lock", "CACHEDIR.TAG")) {
        $path = Join-Path $InstallDir $stale
        if (Test-Path $path) {
            Remove-Item -Recurse -Force $path
            Write-Host "Removed old venv layout item: $stale"
        }
    }
}

$Existing = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
if ($Existing) {
    Stop-Service -Name $ServiceName -Force -ErrorAction SilentlyContinue
    sc.exe delete $ServiceName | Out-Null
    Start-Sleep -Seconds 2
}

sc.exe create $ServiceName binPath= "`"$Python`" -I -m netllm_cli serve -q" start= auto DisplayName= "netllm Agent"

$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
$NewPath = Get-UpdatedUserPath $UserPath $InstallDir
if ($NewPath -ne $UserPath) {
    [Environment]::SetEnvironmentVariable("Path", $NewPath, "User")
    Write-Host "Updated user PATH with $InstallDir (open a new terminal for netllm)"
}

Write-Host "Registered $ServiceName — run: netllm start"
