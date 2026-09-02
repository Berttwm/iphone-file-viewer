# Building the installer

**Windows only.** PyInstaller doesn't cross-compile - it has to run *on* the
target OS to produce that OS's binary - and Inno Setup only produces Windows
installers. macOS and Linux don't have an installer here; use the
[pip install path](README.md#install) on those platforms.

## Requirements

```bash
pip install pyinstaller
```

[Inno Setup](https://jrsoftware.org/isinfo.php) (free) - `winget install JRSoftware.InnoSetup`.

## Build

```bash
pyinstaller --noconfirm --onefile --windowed \
  --name "iPhone Recent Files" \
  --icon icon.ico \
  --collect-all pymobiledevice3 \
  --collect-all pillow_heif \
  --hidden-import PIL._tkinter_finder \
  iphone_viewer.py
```

`--collect-all pymobiledevice3` matters - it's a large package with a lot of
service modules PyInstaller's default import scanner won't all discover on
its own. Produces `dist/iPhone Recent Files.exe` (~95MB, everything bundled -
Python runtime, Tk, Pillow, pymobiledevice3 and its dependencies).

Then compile the installer:

```bash
ISCC.exe installer.iss
```

Produces `Output/iPhone-Recent-Files-Setup.exe`. Per-user install (no admin/UAC
prompt), Start Menu entry, optional desktop shortcut (checked by default),
proper uninstaller registered with Windows.

## What's verified, what isn't

Both the raw exe and the compiled installer were actually run end-to-end -
not just built - launched from `dist/`, then from the installer's real
install location, confirmed against a live iPhone. `ffmpeg` is a separate
runtime dependency either way (not bundled); video frame preview needs it on
`PATH` same as the source install.
