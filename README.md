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
  Nothing is written to disk.
- **Click** a video under `VIDEO_PREVIEW_MAX_BYTES` (250MB) → downloads the
  full file into the ephemeral open-cache (see below) and asks ffmpeg for one
  frame. iPhone videos put their moov atom (the index ffmpeg needs) at the
  *end* of the file, not the start, so there's no cheap way to grab just a
  prefix — confirmed by testing, along with a from-scratch HTTP range-proxy
  meant to stream only the needed bytes, which got real ffmpeg traffic
  working but proved too fragile under retry/error conditions to trust for a
  thumbnail. Above the cap, only icon + metadata show, to keep "click to
  preview" from turning into a multi-minute wait on a multi-GB clip.
- **Double-click** any file → downloads it once into a per-session temp folder
  and opens it with your OS's default viewer. That folder is deleted
  automatically when you close the app — nothing lingers on disk afterward.
- **Ctrl/Shift-click** to select several rows, then **Transfer selected** to
  copy them permanently to the destination shown in the toolbar (**Change...**
  picks a different folder, default `~/Downloads/iPhone Transfer`). This is
  the one action that leaves a lasting copy on your machine — everything else
  (preview, single-file open) is memory-only or cleaned up automatically. The
  app does **not** open that folder for you afterward — Explorer/Finder can
  hold a file lock while generating a thumbnail for whatever's inside, which
  looks exactly like a stuck/leaked file even though nothing in this app is
  holding it open.
- Transfers process **smallest file first**, regardless of selection order, so
  quick wins land immediately and large/slow files are always last — by the
  time a big video is the only thing left, everything else is already saved.
- Transfers show a **live progress bar** (current filename, bytes done/total,
  MB/s, ETA, which file out of how many) and a **Cancel** button. Cancelling
  stops before or within the file in progress — every file that had already
  finished stays exactly as downloaded; a file cancelled mid-download is
  deleted (it would otherwise look complete while actually being corrupt), and
  each file downloads to a `.partial` name, renamed only once complete, so an
  abrupt crash/kill (not just a graceful Cancel) can't leave a corrupt file
  under a name that looks finished either.
- Local filenames are folder-prefixed (`150APPLE_IMG_0001.HEIC`) because iOS
  resets its `IMG_####` counter per `DCIM/xxxAPPLE` folder — plain basenames
  collide across folders once more than one is involved.
- The file list has a scrollbar, so it stays usable even with a folder full
  of hundreds of photos.
- If the ephemeral open-cache (see above) can't be fully cleaned up when you
  close the app — because some other app still has a file open — you get a
  dialog naming exactly which file and where, instead of it silently lingering.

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
5. Ctrl-click a few more photos, optionally hit **Change...** to pick a
   destination, then **Transfer selected** → the progress bar tracks bytes
   transferred across the whole batch; **Cancel** stops cleanly at any point.
6. Double-click a video instead → it downloads once and opens in your default
   player; that copy disappears when you close the app.

## Install

```bash
pip install -r requirements.txt
```

### Platform prerequisites (not pip-installable)

- **Windows**: install the [Apple Devices app](https://apps.microsoft.com/detail/9np83lwlpz9k)
  from the Microsoft Store (free). It installs Apple's USB driver
  (`usbmuxd`-equivalent) that this app talks to.
- **macOS**: nothing extra — `usbmuxd` is built into the OS.
- **Linux**: `sudo apt install usbmuxd libimobiledevice6` (or your distro's
  equivalent). If `tkinter` isn't already present: `sudo apt install python3-tk`.
- **All platforms**: `ffmpeg` on your `PATH`, for video frame previews
  (e.g. `winget install ffmpeg`, `brew install ffmpeg`, `apt install ffmpeg`).
  Everything else works fine without it - video rows just fall back to
  icon + metadata, with the reason shown inline.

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

## On transfer speed

AFC (this app's protocol) tops out noticeably lower than what Windows' MTP
driver can sometimes hit, and that's not fixable from here: AFC runs through
`usbmuxd`'s local TCP-loopback tunnel over the same physical USB link, adding
a layer MTP's kernel-mode driver doesn't have. A real benchmark (serial reads
vs. 4 and 8 parallel file handles, verified byte-identical via SHA256) showed
only a ~5% gain from parallelism — the bottleneck is the tunnel/USB link
itself, already close to saturated, not client-side chunking inefficiency. If
a specific transfer feels slow, a different cable or a direct USB port
(no hub) is more likely to help than anything in this app.
