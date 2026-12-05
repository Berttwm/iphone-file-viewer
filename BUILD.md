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

## The fast path: after any source change

```powershell
.\rebuild_and_install.ps1
```

Rebuilds the exe, recompiles the installer, and silently reinstalls it -
the desktop shortcut and Start Menu entry immediately run the new build.
This is the loop for "change the code, see it on the desktop app": edit
`iphone_viewer.py`, run the script, done. It doesn't touch the GitHub
release - that's a separate, deliberate step (see below) since not every
local rebuild should go out to other people.

Add `-BuildOnly` to produce the EXE and installer without reinstalling the app.

## Build (what the script above actually runs)

```bash
pyinstaller --noconfirm --onefile --windowed \
  --name "iPhone Recent Files" \
  --icon icon.ico \
  --add-data "icon.ico;." \
  --add-data "icon.png;." \
  --collect-all pymobiledevice3 \
  --collect-all pillow_heif \
  --hidden-import PIL._tkinter_finder \
  iphone_viewer.py
```

`--collect-all pymobiledevice3` matters - it's a large package with a lot of
service modules PyInstaller's default import scanner won't all discover on
its own. `--icon icon.ico` only sets the .exe file's own Explorer/taskbar
icon - it does NOT make `icon.ico`/`icon.png` available to the running app
for `set_window_icon()`'s in-window title-bar icon; that needs the separate
`--add-data` flags (`;.` on Windows, `:.` on macOS/Linux) to actually bundle
them as files the frozen app can open via `sys._MEIPASS` at runtime. Missing
this was a real bug in the first build - the packaged exe's file/taskbar icon
looked right, but its own window used Tk's default icon, because
`set_window_icon()` was silently failing (caught, so the app still launched
fine) rather than crashing loudly. Produces `dist/iPhone Recent Files.exe`
(~95MB, everything bundled - Python runtime, Tk, Pillow, pymobiledevice3 and
its dependencies).

Then compile the installer:

```bash
ISCC.exe installer.iss
```

Produces `Output/iPhone-Recent-Files-Setup.exe`. Per-user install (no admin/UAC
prompt), Start Menu entry, optional desktop shortcut (checked by default),
proper uninstaller registered with Windows.

`build/`, `dist/`, and `Output/` are all gitignored - they're regenerable
byproducts, not source. Don't commit a built exe; it belongs as a GitHub
Release asset instead (a binary in git history bloats every future clone
forever, a release asset doesn't).

## Publishing a build to the GitHub Release

Local rebuilds via the script above only update your own desktop app. To
also update what other people download from
[Releases](https://github.com/Berttwm/iphone-file-viewer/releases), bump
`AppVersion`, test the build, and publish a matching version from the tested
commit. For example:

```bash
gh release create v1.0.1 "Output/iPhone-Recent-Files-Setup.exe" --target <commit> --title "v1.0.1" --notes-file <release-notes>
```

Use a new version so people can still download an earlier installer if needed.

## What's verified, what isn't

Both the raw exe and the compiled installer were actually run end-to-end -
not just built - launched from `dist/`, then from the installer's real
install location, confirmed against a live iPhone. `ffmpeg` is a separate
runtime dependency either way (not bundled); video frame preview needs it on
`PATH` same as the source install.
