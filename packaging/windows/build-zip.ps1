param(
    [string]$Version = "0.2.3.5"
)

# Builds dist/netllm-<version>-windows-x64.zip: a standalone CPython with
# netllm installed into it (packaging/build_portable.py) plus netllm.cmd and
# install-service.ps1. Unzips and runs from any folder: nothing in the tree
# names the build machine's paths (the old venv layout embedded
# D:\a\...\stage\...\python.exe in Scripts\netllm.exe and the runner's
# C:\hostedtoolcache\... in pyvenv.cfg, so it ran nowhere else).

$ErrorActionPreference = "Stop"
$Root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$Stage = Join-Path $Root "packaging\windows\stage"
$Dist = Join-Path $Root "dist"
$Prefix = Join-Path $Stage "netllm"

Remove-Item -Recurse -Force $Stage -ErrorAction SilentlyContinue
New-Item -ItemType Directory -Force -Path $Prefix | Out-Null
New-Item -ItemType Directory -Force -Path $Dist | Out-Null

Push-Location $Root
try {
    # Any Python 3.11+ can drive the builder; uv provides one if the host has none.
    uv run --no-project --python 3.12 python packaging/build_portable.py $Prefix
    if ($LASTEXITCODE -ne 0) { throw "build_portable.py failed ($LASTEXITCODE)" }
} finally {
    Pop-Location
}

Copy-Item (Join-Path $PSScriptRoot "install-service.ps1") (Join-Path $Prefix "install-service.ps1")

# -I: ignore PYTHONPATH/PYTHONHOME and user site-packages.
@'
@echo off
"%~dp0python\python.exe" -I -m netllm_cli %*
'@ | Set-Content -Encoding ASCII (Join-Path $Prefix "netllm.cmd")

$ZipName = "netllm-$Version-windows-x64.zip"
Compress-Archive -Path (Join-Path $Prefix "*") -DestinationPath (Join-Path $Dist $ZipName) -Force
Write-Host "Built $(Join-Path $Dist $ZipName)"
