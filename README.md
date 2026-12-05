# iPhone Recent Files

A small desktop app that watches for a USB-connected iPhone/iPad and lists
the newest photos/videos — click to preview, double-click to open, or select
several and transfer them permanently. Built because Windows' MTP/Explorer
view of an iPhone can get stuck showing stale folders; this talks to the
phone over a different protocol (AFC) that doesn't share that failure mode.

![Main window with file list](docs/screenshot-list.png)

## Install

**Windows, no Python needed:** download `iPhone-Recent-Files-Setup.exe` from
[Releases](https://github.com/Berttwm/iphone-file-viewer/releases), run it,
and launch from the Start Menu or desktop shortcut it creates. Per-user
install, no admin prompt.

**macOS, Linux, or running from source on Windows:**

```bash
pip install -r requirements.txt
python iphone_viewer.py
```

(Building the Windows installer yourself, or a macOS/Linux one — which
doesn't exist yet, see [BUILD.md](BUILD.md) for why — also starts here.)

**Also needed, not pip-installable, on every platform including the Windows
installer:**

- **Windows**: [Apple Devices app](https://apps.microsoft.com/detail/9np83lwlpz9k)
  from the Microsoft Store (free) — installs Apple's USB driver.
- **macOS**: nothing extra.
- **Linux**: `sudo apt install usbmuxd libimobiledevice6 python3-tk` (or your
  distro's equivalent).
- **All platforms**: `ffmpeg` on your `PATH`, only for video frame previews
  (`winget install ffmpeg` / `brew install ffmpeg` / `apt install ffmpeg`).
  Everything else works fine without it. Not bundled by the Windows
  installer either — same requirement either way.

## Using it

**1. Plug in your phone and unlock it.** Tap "Trust This Computer" if
prompted. The app picks this up on its own — no button to press:

```
Waiting for device...  →  Connecting to <serial>...  →  Connected: <name> - scanning...
```

...and then the list fills in, newest first (shown above).

**2. Click a photo to preview it.** Nothing is saved to disk — it's decoded
straight into memory. Click a video under 250MB and it grabs one frame with
`ffmpeg` instead (bigger videos show icon + info only, so a click never
turns into a multi-minute wait):

![Preview pane](docs/screenshot-preview.png)

**3. Double-click any file to open it** with your normal viewer/player. That
copy lives in a temp folder that's deleted automatically when you close the
app.

**4. Select several files (Ctrl/Shift-click) to transfer them permanently.**
Pick a destination with **Change...**, then **Transfer selected**. A live
progress bar tracks bytes, speed, and ETA. If the phone briefly stops
responding, the app reconnects and continues the current file. **Cancel**
keeps files that already finished.

![Transfer with progress bar](docs/screenshot-transfer.png)

## Notable features

- **Event-driven device detection** — reacts to a `usbmuxd` push
  notification, no polling loop.
- **Memory-only photo preview** — decoded straight from bytes, never
  written to disk. Video preview needs a temp download (see
  [ARCHITECTURE.md](ARCHITECTURE.md) for why).
- **Smallest-file-first transfer order** with live MB/s + ETA, so a large
  file never silently blocks quick ones.
- **Crash-safe transfers** — atomic `.partial` → final rename, so a
  crash/cancel never leaves a corrupt file under a finished-looking name.
- **Collision-safe filenames** — folder-prefixed, since iOS reuses filename
  counters across `DCIM` folders.
- **Download speed was investigated three ways** (concurrent reads, separate
  AFC sessions, larger request sizes) — none helped; the device hard-caps
  every single read at 4MB no matter what. Real numbers in
  [ARCHITECTURE.md](ARCHITECTURE.md).

## Test

```bash
python -m unittest test_iphone_viewer -v
```

Pure-logic tests always run; AFC integration tests auto-skip without a
connected device.

## More detail

[ARCHITECTURE.md](ARCHITECTURE.md) covers the "why" behind all of the above —
protocol choice, the video-preview investigation, the parallel-download
benchmarks, crash safety, resource cleanup, and testing approach.
[BUILD.md](BUILD.md) covers building the Windows installer (and why there
isn't a macOS/Linux one yet).
