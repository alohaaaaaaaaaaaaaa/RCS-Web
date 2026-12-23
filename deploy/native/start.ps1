# RCS-Web one-command start (Windows host).
# Usage:
#   powershell -ExecutionPolicy Bypass -File deploy\native\start.ps1
#   ... -Port 8000 -SkipKernel        # BFF only (connects to existing kernel)
#
# ASCII-only on purpose: Windows PowerShell 5.1 reads BOM-less UTF-8 as ANSI.
param(
  [int]$Port = 8000,
  [int]$KernelPort = 18080,
  [switch]$SkipKernel,
  [string]$RepoRoot = ""
)

$ErrorActionPreference = "Stop"
if (-not $RepoRoot) { $RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path }
Write-Host "[rcs-web] repo: $RepoRoot"

# 1) frontend artifacts
$dist = Join-Path $RepoRoot "web\dist\index.html"
if (-not (Test-Path $dist)) {
  throw "web/dist missing. Build it first: cd web; pnpm install; pnpm build"
}

# 2) kernel (WSL) unless skipped
if ((-not $SkipKernel) -and ($env:MODE -ne "center")) {
  $wsl = Get-Command wsl -ErrorAction SilentlyContinue
  if ($null -eq $wsl) {
    Write-Warning "WSL not found. Start kernel manually or pass -SkipKernel."
  } else {
    $script = (Join-Path $RepoRoot "deploy\native\kernel-run.sh").Replace('\', '/')
    $wslPath = "/mnt/" + $script.Substring(0, 1).ToLower() + $script.Substring(2)
    Write-Host "[rcs-web] starting kernel (WSL): $wslPath"
    # Windows process variables are not forwarded to the WSL kernel by default.
    $kernelFlags = @()
    foreach ($key in 'OPENTCS_AUTO_ENABLE_DRIVERS', 'OPENTCS_AUTO_PARK', 'OPENTCS_AUTO_RECHARGE') {
      $value = [Environment]::GetEnvironmentVariable($key)
      if ($value) {
        if ($value -cnotin 'true', 'false') { throw "$key must be true or false" }
        $kernelFlags += "$key=$value"
      }
    }
    $priorWSL = $env:WSLENV
    try {
      $env:WSLENV = (@($priorWSL, 'KERNEL_API_KEY/u', 'RCS_ADMISSION_PORT/u') |
        Where-Object { $_ }) -join ':'
      & wsl -d Ubuntu-24.04 -- env KERNEL_PORT=$KernelPort @kernelFlags sh $wslPath
    } finally {
      $env:WSLENV = $priorWSL
    }
    if ($LASTEXITCODE -ne 0) { throw "kernel start failed" }
  }
}

# 3) BFF (serves API + web dist)
$env:KERNEL_BASE_URL = if ($env:KERNEL_BASE_URL) { $env:KERNEL_BASE_URL } else { "http://127.0.0.1:$KernelPort/v1" }
$env:DATABASE_URL = if ($env:DATABASE_URL) { $env:DATABASE_URL } else { "sqlite+aiosqlite:///" + ((Join-Path $RepoRoot "backend\data\rcs-web.db") -replace '\\', '/') }
if (-not $env:BIND) { $env:BIND = "127.0.0.1" }
if (-not $env:VDA_MQTT_HOST) { $env:VDA_MQTT_HOST = "127.0.0.1" }
# Persistent credentials are loaded by the backend from environment or backend/.env.

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
  throw "uv not found. Install uv first: https://docs.astral.sh/uv/"
}

$backend = Join-Path $RepoRoot "backend"
if ($env:DATABASE_URL -like "sqlite*") {
  # SQLite: app creates tables on startup (Alembic baseline is PostgreSQL-only SQL)
  $env:DB_AUTOCREATE = if ($env:DB_AUTOCREATE) { $env:DB_AUTOCREATE } else { "true" }
  Write-Host "[rcs-web] SQLite: DB_AUTOCREATE=$env:DB_AUTOCREATE"
} else {
  # PostgreSQL: migrate before starting the BFF
  $env:DB_AUTOCREATE = if ($env:DB_AUTOCREATE) { $env:DB_AUTOCREATE } else { "false" }
  Write-Host "[rcs-web] running alembic upgrade head ..."
  Push-Location $backend
  try {
    & uv run alembic upgrade head
    if ($LASTEXITCODE -ne 0) { throw "alembic upgrade failed" }
  } finally {
    Pop-Location
  }
}

New-Item -ItemType Directory -Force -Path (Join-Path $RepoRoot "backend\data") | Out-Null
Write-Host "[rcs-web] BFF on ${env:BIND}:$Port"
Write-Host "[rcs-web] open http://127.0.0.1:$Port  (first run: create site + admin in the web UI)"

Start-Process -FilePath "uv" -ArgumentList @(
  "run", "uvicorn", "app.main:app", "--host", $env:BIND, "--port", "$Port",
  "--no-proxy-headers", "--no-access-log"
) -WorkingDirectory $backend -NoNewWindow
