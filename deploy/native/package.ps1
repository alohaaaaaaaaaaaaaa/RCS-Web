# 构建 Windows 交付包：dist\rcs-web-<version>-win-x64.zip
# 用法：powershell -ExecutionPolicy Bypass -File deploy\native\package.ps1 [-Version 0.1.0] [-KernelDist D:\opentcs-dist]
param(
  [string]$Version = "0.1.0",
  [string]$KernelDist = ""
)

$ErrorActionPreference = "Stop"
$repo = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$out = Join-Path $repo "dist"
$pkg = Join-Path $out ("rcs-web-" + $Version)

if (-not (Test-Path (Join-Path $repo "web\dist\index.html"))) {
  throw "web/dist missing. Build it first: cd web; pnpm install; pnpm build"
}

if (Test-Path $pkg) { Remove-Item $pkg -Recurse -Force }
New-Item -ItemType Directory -Force -Path $pkg | Out-Null

Write-Host "[package] backend"
robocopy (Join-Path $repo "backend") (Join-Path $pkg "backend") /E /NFL /NDL /NJH /NJS /XD ".venv" "__pycache__" ".pytest_cache" ".ruff_cache" "data" | Out-Null

Write-Host "[package] web dist"
New-Item -ItemType Directory -Force -Path (Join-Path $pkg "web") | Out-Null
Copy-Item (Join-Path $repo "web\dist") (Join-Path $pkg "web\dist") -Recurse -Force

if ($KernelDist -and (Test-Path $KernelDist)) {
  Write-Host "[package] kernel"
  New-Item -ItemType Directory -Force -Path (Join-Path $pkg "kernel") | Out-Null
  Copy-Item (Join-Path $KernelDist "*") (Join-Path $pkg "kernel") -Recurse -Force
} else {
  Write-Warning "KernelDist not provided; package will not include kernel distribution."
}

Write-Host "[package] deploy / docs / scripts / README"
foreach ($d in @("deploy", "docs", "scripts")) {
  $src = Join-Path $repo $d
  if (Test-Path $src) {
    Copy-Item $src (Join-Path $pkg $d) -Recurse -Force
  } else {
    Write-Warning "$d not found; skipped (docs/ is gitignored)"
  }
}
Copy-Item (Join-Path $repo "README.md") (Join-Path $pkg "README.md") -Force

$zip = Join-Path $out ("rcs-web-" + $Version + "-win-x64.zip")
if (Test-Path $zip) { Remove-Item $zip -Force }
Compress-Archive -Path $pkg -DestinationPath $zip -CompressionLevel Optimal
Write-Host ("OK: {0}" -f $zip)
