<#
.SYNOPSIS
  Build Windows installer (Inno Setup .exe), Portable .zip, and SHA256SUMS.txt
  for Qwen4 GPU Operations Console.
#>
param(
    [string]$Version = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Set-Location $RepoRoot

if (-not $Version) {
    $Version = (python -c "import sys; sys.path.insert(0, '.'); from app.version import APP_VERSION; print(APP_VERSION)").Trim()
}
if (-not $Version) {
    throw "Could not determine APP_VERSION from app/version.py"
}

Write-Host "=== Building Qwen4Console v$Version ===" -ForegroundColor Cyan

# Clean previous outputs
foreach ($d in @("build", "dist")) {
    if (Test-Path $d) { Remove-Item -Recurse -Force $d }
}
New-Item -ItemType Directory -Path "dist\release" -Force | Out-Null

# 1. PyInstaller onedir bundle
Write-Host "[1/4] Running PyInstaller..." -ForegroundColor Yellow
python -m PyInstaller --clean --noconfirm packaging\qwen4_console.spec
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed ($LASTEXITCODE)" }

$ExePath = Join-Path $RepoRoot "dist\Qwen4Console\Qwen4Console.exe"
if (-not (Test-Path $ExePath)) { throw "Missing built executable: $ExePath" }

# Smoke-test built binary (version + worker help)
Write-Host "[2/4] Smoke-testing built Qwen4Console.exe..." -ForegroundColor Yellow
$verOut = & $ExePath --version
Write-Host "  --version => $verOut"

# 2. Build Portable ZIP (adds portable.flag so data stays next to exe in ./data)
Write-Host "[3/4] Creating Portable ZIP..." -ForegroundColor Yellow
$PortableStage = Join-Path $RepoRoot "dist\portable_stage\Qwen4Console"
New-Item -ItemType Directory -Path $PortableStage -Force | Out-Null
Copy-Item -Path (Join-Path $RepoRoot "dist\Qwen4Console\*") -Destination $PortableStage -Recurse -Force
Set-Content -Path (Join-Path $PortableStage "portable.flag") -Value "portable mode: user data stored in ./data" -Encoding UTF8

$PortableZip = Join-Path $RepoRoot "dist\release\Qwen4Console-Portable-v$Version-win64.zip"
Compress-Archive -Path (Join-Path $RepoRoot "dist\portable_stage\Qwen4Console") -DestinationPath $PortableZip -CompressionLevel Optimal -Force

# 3. Build Inno Setup Installer EXE
Write-Host "[4/4] Building Inno Setup Installer..." -ForegroundColor Yellow
$IsccCandidates = @(
    (Get-Command "iscc" -ErrorAction SilentlyContinue | Select-Object -ExpandProperty Source -ErrorAction SilentlyContinue),
    "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
    "C:\Program Files\Inno Setup 6\ISCC.exe"
) | Where-Object { $_ -and (Test-Path $_) }

$Iscc = $IsccCandidates | Select-Object -First 1
if (-not $Iscc) {
    throw "Inno Setup 6 (ISCC.exe) not found! Install Inno Setup 6 or run inside GitHub Actions windows-latest."
}

& $Iscc "/DMyAppVersion=$Version" (Join-Path $RepoRoot "packaging\installer.iss")
if ($LASTEXITCODE -ne 0) { throw "Inno Setup build failed ($LASTEXITCODE)" }

# 4. Generate SHA256SUMS.txt
$ReleaseDir = Join-Path $RepoRoot "dist\release"
$SumLines = @()
Get-ChildItem -Path $ReleaseDir -File | Where-Object { $_.Name -ne "SHA256SUMS.txt" } | Sort-Object Name | ForEach-Object {
    $hash = (Get-FileHash -Path $_.FullName -Algorithm SHA256).Hash.ToLowerInvariant()
    $SumLines += "$hash  $($_.Name)"
}
$SumFile = Join-Path $ReleaseDir "SHA256SUMS.txt"
[System.IO.File]::WriteAllText($SumFile, ($SumLines -join "`n") + "`n", (New-Object System.Text.UTF8Encoding($false)))

Write-Host "`n=== Release Artifacts Ready ===" -ForegroundColor Green
Get-ChildItem -Path $ReleaseDir | Format-Table Name, Length -AutoSize
Get-Content $SumFile
