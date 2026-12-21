# Build in a clean checkout after pnpm build.
param(
  [string]$Version = "",
  [string]$KernelDist = ""
)
$ErrorActionPreference = "Stop"
$packageArgs = @("--platform", "win-x64")
if ($Version) { $packageArgs += @("--version", $Version) }
if ($KernelDist) { $packageArgs += @("--kernel-dist", $KernelDist) }
& python (Join-Path $PSScriptRoot "package_native.py") @packageArgs
if ($LASTEXITCODE -ne 0) { throw "Native package creation failed" }
