# Rebuilds the exe, recompiles the installer, and silently reinstalls it -
# the one-command way to push a source change to the actual desktop app.
# Windows only (see BUILD.md). Run from this directory.

param([switch]$BuildOnly)

$ErrorActionPreference = "Stop"

Write-Output "1/3 Building exe..."
py -3.12 -m PyInstaller --noconfirm --onefile --windowed `
  --name "iPhone Recent Files" `
  --icon icon.ico `
  --add-data "icon.ico;." `
  --add-data "icon.png;." `
  --collect-all pymobiledevice3 `
  --collect-all pillow_heif `
  --hidden-import PIL._tkinter_finder `
  iphone_viewer.py
if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }

Write-Output "2/3 Compiling installer..."
$iscc = "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe"
if (-not (Test-Path $iscc)) { $iscc = "ISCC.exe" }  # fall back to PATH
& $iscc installer.iss
if ($LASTEXITCODE -ne 0) { throw "Inno Setup compile failed" }
if ($BuildOnly) { return }

Write-Output "3/3 Reinstalling..."
$installer = Join-Path $PSScriptRoot 'Output/iPhone-Recent-Files-Setup.exe'
$result = Start-Process -FilePath $installer -ArgumentList '/VERYSILENT','/SUPPRESSMSGBOXES','/NORESTART' -WindowStyle Hidden -Wait -PassThru
if ($result.ExitCode -ne 0) { throw "Installer exited with code $($result.ExitCode)" }
Write-Output "Done. The desktop app and Start Menu entry now run the new build."
