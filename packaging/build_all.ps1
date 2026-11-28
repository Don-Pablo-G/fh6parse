# Build Windows (native) and Raspberry Pi kiosk (Docker ARM) one-file packages.
$ErrorActionPreference = "Stop"
$Root = Resolve-Path (Join-Path $PSScriptRoot "..")
Set-Location $Root

$Version = python -c "from fh6parse._version import __version__; print(__version__)"
$Stamp = python -c "from fh6parse._version import package_stamp; print(package_stamp())"
if (-not $Version) { throw "could not read package version" }
if (-not $Stamp) { throw "could not read package stamp" }

Write-Host "==> Windows one-file (v$Stamp)"
& (Join-Path $PSScriptRoot "build_windows.bat")
if ($LASTEXITCODE -ne 0) { throw "Windows build failed" }

Write-Host "==> Raspberry Pi one-file (Docker ARM)"
& (Join-Path $PSScriptRoot "build_raspberry_docker.ps1")

Write-Host "==> Versioned packages"
New-Item -ItemType Directory -Force -Path "dist\packages" | Out-Null
Copy-Item -Force "packaging\USAGE.txt" "dist\packages\USAGE.txt"
Copy-Item -Force "packaging\LINUX-KIOSK.md" "dist\packages\LINUX-KIOSK.md"
Copy-Item -Force "packaging\LINUX-KIOSK.pdf" "dist\packages\LINUX-KIOSK.pdf"
Copy-Item -Force "packaging\LINUX-KIOSK-WIRING.pdf" "dist\packages\LINUX-KIOSK-WIRING.pdf"
Copy-Item -Force "packaging\LINUX-KIOSK-PL.md" "dist\packages\LINUX-KIOSK-PL.md"
Copy-Item -Force "packaging\LINUX-KIOSK-PL.pdf" "dist\packages\LINUX-KIOSK-PL.pdf"
Copy-Item -Force "packaging\HARDWARE.md" "dist\packages\HARDWARE.md"
if (Test-Path "packaging\HARDWARE.pdf") {
    Copy-Item -Force "packaging\HARDWARE.pdf" "dist\packages\HARDWARE.pdf"
}
if (Test-Path "packaging\hardware-archive") {
    Copy-Item -Force -Recurse "packaging\hardware-archive" "dist\packages\hardware-archive"
}

$winStamped = "fh6parse-$Stamp-windows-x64"
$winPlain = "fh6parse-$Version-windows-x64"
Copy-Item -Force -LiteralPath "dist\windows\fh6parse.exe" -Destination "dist\packages\$winStamped.exe"
Copy-Item -Force -LiteralPath "dist\windows\fh6parse.exe" -Destination "dist\packages\$winPlain.exe"
$zip = Join-Path (Resolve-Path "dist\packages").Path "$winStamped.zip"
if (Test-Path -LiteralPath $zip) { Remove-Item -LiteralPath $zip }
Compress-Archive -LiteralPath "dist\packages\$winStamped.exe" -DestinationPath $zip

function Pack-Pi {
    param(
        [Parameter(Mandatory = $true)][string]$SrcDir,
        [Parameter(Mandatory = $true)][string]$ArchName
    )
    $bin = Join-Path $SrcDir "fh6parse"
    if (-not (Test-Path $bin)) { throw "missing $bin" }
    $stage = Join-Path "dist\packages" "_stage-$ArchName"
    if (Test-Path $stage) { Remove-Item -Recurse -Force $stage }
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    Copy-Item $bin (Join-Path $stage "fh6parse")
    Copy-Item "packaging\fh6parse-kiosk.ini.example" $stage
    Copy-Item "packaging\fh6parse-kiosk.service" $stage
    Copy-Item "packaging\LINUX-KIOSK.md" $stage
    if (Test-Path "packaging\LINUX-KIOSK-WIRING.pdf") {
        Copy-Item "packaging\LINUX-KIOSK-WIRING.pdf" $stage
    }
    Copy-Item "packaging\USAGE.txt" $stage
    $tarName = "fh6parse-$Stamp-raspberrypi-$ArchName.tar.gz"
    $absStage = (Resolve-Path $stage).Path
    $absOut = (Resolve-Path "dist\packages").Path
    tar -C $absStage -czf (Join-Path $absOut $tarName) .
    Remove-Item -Recurse -Force $stage
    Write-Host "Packaged dist\packages\$tarName"
}

Pack-Pi -SrcDir "dist\raspberry-armv7" -ArchName "armv7"
Pack-Pi -SrcDir "dist\raspberry-aarch64" -ArchName "aarch64"

Get-ChildItem "dist\packages" | Format-Table Name, Length
Write-Host "Done. v$Stamp"
