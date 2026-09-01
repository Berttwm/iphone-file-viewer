# iPhone Recent Files

Small desktop app that watches for a USB-connected iPhone/iPad and lists the
newest photos/videos, click-to-preview, double-click-to-open. Built because
Windows' MTP/Explorer view of an iPhone can get stuck showing stale folders;
this talks to the phone directly over AFC (the same protocol iTunes/Finder use),
which is a separate channel from MTP and doesn't share its failure modes.

## How it works

- Device detection is **event-driven**, not polled: it holds open a `Listen`
  subscription on `usbmuxd` and reacts to Attach/Detach events pushed by the OS.
- On connect, it scans the 2 newest `DCIM/xxxAPPLE` folders (where new media
  actually lands) and lists them newest-first. "Load older" expands the scan.
- **Click** a photo → fetched straight into memory and decoded for preview.
  Nothing is written to disk. Videos show icon + metadata only (no frame
  extraction — that needs ffmpeg and a full download of a possibly-huge file
  just for one frame; not worth it for a preview pane).
- **Double-click** any file → downloads it once into a per-session temp folder
  and opens it with your OS's default viewer. That folder is deleted
  automatically when you close the app — nothing lingers on disk afterward.
- **Ctrl/Shift-click** to select several rows, then **Transfer selected** to
  copy them permanently to `~/Downloads/iPhone Transfer` (opens that folder
  when done). This is the one action that leaves a lasting copy on your
  machine — everything else (preview, single-file open) is memory-only or
  cleaned up automatically.
- The file list has a scrollbar, so it stays usable even with a folder full
  of hundreds of photos.

## Example

1. Plug in an iPhone and unlock it (tap "Trust" if prompted).
2. Run the app — the status bar goes from "Waiting for device..." to
   "Connected: `<device name>` - scanning..." to something like
   `643 files (newest 2 folders)`, automatically, no button press needed.
3. The table fills in, newest first:

   ```
   Name                 Date                 Size     Folder
   🎥 IMG_0304.MP4      2026-09-01 00:20     11.3 MB  150APPLE
   🎥 IMG_0294.MOV      2026-08-31 23:35     13595 MB 150APPLE
   📷 IMG_0310.JPG      2026-09-01 18:15     0.1 MB   150APPLE
   ```

4. Click `IMG_0310.JPG` → its thumbnail appears in the right-hand panel
   within about a second, nothing written to disk.
5. Ctrl-click a few more photos, then **Transfer selected** → they're copied
   to `~/Downloads/iPhone Transfer`, which opens automatically when done.
6. Double-click a video instead → it downloads once and opens in your default
   player; that copy disappears when you close the app.

## Install

```bash
pip install -r requirements.txt
```

### Platform prerequisites (the USB/pairing layer, not pip-installable)

- **Windows**: install the [Apple Devices app](https://apps.microsoft.com/detail/9np83lwlpz9k)
  from the Microsoft Store (free). It installs Apple's USB driver
  (`usbmuxd`-equivalent) that this app talks to.
- **macOS**: nothing extra — `usbmuxd` is built into the OS.
- **Linux**: `sudo apt install usbmuxd libimobiledevice6` (or your distro's
  equivalent). If `tkinter` isn't already present: `sudo apt install python3-tk`.

## Run

```bash
python iphone_viewer.py
```

Unlock the phone and tap "Trust This Computer" if prompted.

## Test

```bash
python -m unittest test_iphone_viewer -v
```

Pure-logic tests always run. The AFC integration tests auto-skip if no Apple
device is attached over USB.
