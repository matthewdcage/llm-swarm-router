# Unzip the built Windows package somewhere new and prove it runs:
# CLI, init, agent /health. Mirrors smoke-linux-packages.sh.
#
# The old smoke only checked that Scripts\netllm.exe existed in the zip. That
# file was exactly the broken part: its launcher stub named the runner's
# D:\a\...\stage path, so it failed on every machine but the one that built it.
$ErrorActionPreference = "Stop"
$Root = Split-Path (Split-Path $PSScriptRoot -Parent) -Parent
$Zip = Get-ChildItem (Join-Path $Root "dist/netllm-*-windows-x64.zip") | Select-Object -First 1
if (-not $Zip) { throw "no windows zip in dist/" }

# Remove the build tree so nothing can quietly resolve back into it.
Remove-Item -Recurse -Force (Join-Path $Root "packaging/windows/stage") -ErrorAction SilentlyContinue

$Dir = Join-Path ([IO.Path]::GetTempPath()) ("netllm-zip-smoke-" + [Guid]::NewGuid())
Expand-Archive -Path $Zip.FullName -DestinationPath $Dir -Force
foreach ($item in @("netllm.cmd", "install-service.ps1", "python\python.exe")) {
    if (-not (Test-Path (Join-Path $Dir $item))) { throw "missing $item in zip" }
}
if (Test-Path (Join-Path $Dir "Scripts\netllm.exe")) { throw "zip still ships the old venv launcher" }

$Cmd = Join-Path $Dir "netllm.cmd"
$out = & $Cmd --version
if ($LASTEXITCODE -ne 0 -or "$out" -notmatch "netllm") { throw "netllm --version failed: $out" }
Write-Host $out

& $Cmd init --single --no-global-cli
if ($LASTEXITCODE -ne 0) { throw "netllm init failed" }

$Python = Join-Path $Dir "python\python.exe"
$Log = Join-Path $Dir "serve.log"
$proc = Start-Process -FilePath $Python -ArgumentList @("-I", "-m", "netllm_cli", "serve", "-q") `
    -RedirectStandardOutput $Log -RedirectStandardError "$Log.err" -PassThru -NoNewWindow
try {
    $ok = $false
    for ($i = 0; $i -lt 60; $i++) {
        try {
            $r = Invoke-WebRequest -UseBasicParsing -TimeoutSec 2 "http://127.0.0.1:11400/health"
            if ($r.StatusCode -eq 200) { $ok = $true; break }
        } catch { Start-Sleep -Milliseconds 500 }
    }
    if (-not $ok) {
        Get-Content $Log, "$Log.err" -ErrorAction SilentlyContinue | Select-Object -Last 40
        throw "agent never answered /health"
    }
    Write-Host "agent /health OK"
} finally {
    Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
}
Write-Host "OK: Windows zip unpacks and runs"
