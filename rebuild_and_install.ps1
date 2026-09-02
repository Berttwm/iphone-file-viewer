# Rebuilds the exe, recompiles the installer, and silently reinstalls it -
# the one-command way to push a source change to the actual desktop app.
# Windows only (see BUILD.md). Run from this directory.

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

Write-Output "3/3 Reinstalling..."
& ".\Output\iPhone-Recent-Files-Setup.exe" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART
Write-Output "Done. The desktop app and Start Menu entry now run the new build."
Write-Output "Remember to also: run the tests, and 'gh release upload v1.0.0 Output\iPhone-Recent-Files-Setup.exe --clobber' if this should reach other people too."
