# How it works, and why

The README stays example-driven on purpose. This is the "why" behind it, for
anyone modifying the app or just curious.

## Why AFC instead of MTP

Windows' native "This PC → iPhone" view uses MTP, and that view can get stuck
showing a stale folder tree until you restart the phone or reinstall its
driver. AFC (Apple File Conduit — the protocol iTunes/Finder use) is a
separate service on the phone from the MTP responder, reached over `usbmuxd`
instead of Windows' WPD stack, so it doesn't share MTP's failure modes.

## Device detection: event-driven, not polled

`usbmuxd` supports a `Listen` subscription that pushes Attach/Detach
notifications — the app holds one open and reacts to it, rather than polling
`usbmux list` on a timer. Zero idle cost between events.

## Scanning

The initial list scans the two newest `DCIM/xxxAPPLE` folders. **Show earlier
files** reads up to two older folders per click, starting before the oldest
folder already shown. The list keeps its selection, remains sorted by
modification time and scrolls to the first new row. Refresh rereads the
number of folders currently shown.

## Preview

**Photos** use Pillow and `pillow-heif` to decode a thumbnail in memory.
This includes the AVIF and WebP files seen on the test iPhone. The preview
recognizes `.AAE` files as instructions for editing a matching photo.

**Video** covers use PyAV in the app process. Its seekable input reads the
movie index and initial video packets directly over AFC, even if the index
is at the end of a multi-gigabyte movie. The app keeps the original rotation
and stores the scaled cover in memory. The previous preview copied the full
movie and spawned a console program, which caused the Windows window flash.
Movie size can vary freely. Cover previews have a 32 MiB read budget and a
six-second deadline.

The play button includes the video's duration from the movie metadata, rounded
to the nearest second. The muted preview starts once two samples are ready
and streams the first five seconds. It decodes only the video track and samples
up to eight frames per second. A motion preview has a 96 MiB read budget and
returns to the cover if it cannot start within one second. Changing the
selection or starting a transfer cancels the motion preview.

The pane shows file details immediately. A 100 ms delay lets a sequence of
clicks settle before reading the phone. A new selection cancels the older
request and only the current result reaches the pane. Decoding runs off the
window thread, one preview at a time. A 32-thumbnail cache serves repeat
selections and clears when the phone connection changes.

## Transfer (bulk, permanent copies)

**Order**: smallest file first, regardless of selection order — a large
file is always last, so quick files land immediately and, if a big one is
still running, it's obvious that's what the wait is for.

**Reads**: at most 4MB per request (`MAXIMUM_READ_SIZE`). Small files use a
single read. The app keeps the background task alive until the window gets
its result. Otherwise a stalled request can leave the transfer task eligible
for garbage collection while the UI still shows the last progress update.

**Recovery**: a phone request can wait up to 12 seconds for a response.
After a lost connection or an unanswered request, the app closes that
session and retries twice on the same phone. It checks the source size and
timestamps before seeking to the last byte saved locally. If the phone stays
unavailable or the source changed, the app reports the failure and enables
Transfer again. Cancel is checked between requests and before retrying.

**Crash/cancel safety**: each file gets a fresh `.partial` name and is
renamed to its final name once every expected byte is written (`os.replace`,
atomic on the same filesystem). Cancellation or a handled failure removes
the current partial. A complete copy from an earlier transfer stays in place.

**Filenames**: folder-prefixed (`150APPLE_IMG_0001.HEIC`) via
`local_name_for()`, because iOS resets its `IMG_####` counter per
`DCIM/xxxAPPLE` folder. Without this, two different photos in different
folders can share a basename and silently overwrite each other — or worse,
a size coincidence makes the "already downloaded, skip" check falsely skip
a genuinely different file. Verified with a live test that finds a real
cross-folder collision on whatever phone is attached (skips itself if none
exists in the currently scanned folders).

**Overlapping transfers**: `transfer_selected()` refuses to start a second
transfer while one is already running, rather than silently starting a
second `pull_bulk` concurrently. Without this, a second click would
reassign `self.cancel_event` to the new transfer, orphaning the first one's
- Cancel would only ever reach whichever transfer started last - and both
transfers' progress messages would interleave in the status bar. Traced
from a real screenshot showing 3 rows highlighted in the Treeview but a
transfer that had only processed 1 file; Tk's multi-select mechanism itself
(`selection_add`, what ctrl-click calls internally) was verified separately
and works correctly, so this reentrancy gap was the actual explanation.

## Per-file download speed: three angles tried, none helped

Two separate things were tried, both correctness-verified via whole-file
SHA256 against a serial baseline before even looking at timing:

1. **Multiple concurrent reads within one AFC session** (several `fopen`
   handles on the same connection, each seeked to its own offset, read
   concurrently): ~5% faster (37.3 → 39.0 MB/s on an 884MB file, 4 and 8
   handles tested).
2. **Multiple independent AFC sessions** (separate lockdown connections,
   separate sockets to `usbmuxd`, not just separate handles) splitting one
   file into N sectors downloaded concurrently: tested against the real
   `150APPLE_IMG_0311.MOV` (11.26GB) at two scales -
   - an 800MB validation slice (fast iteration): 2/4/8 sessions all came out
     *slower* than one session (0.85–0.94x);
   - then the **entire file, full scale, to be sure**: serial 560.5s
     (20.1 MB/s) vs. 4 sessions 571.9s (19.7 MB/s) - 0.98x, again no
     benefit, whole-file SHA256 identical either way.

   (Full-file throughput came in lower than the short 800MB slice's - 20 vs.
   37 MB/s - most likely sustained-transfer effects over ~9-10 minutes
   rather than anything about session count, since serial and 4-session ran
   back-to-back under the same conditions and landed within 2% of each
   other either way.)

A third angle, not about concurrency at all: is `MAXIMUM_READ_SIZE` (4MB) a
real limit, or just this library's own conservative choice, leaving a
protocol-level knob on the table? Traced this directly rather than guessing:

- `fread()`'s request just carries a plain `size` field with no documented
  ceiling in the client code - so a raw request for 8/16/32MB in a single
  operation was tried, bypassing the library's auto-splitting entirely. The
  **device itself hard-caps every single read at exactly 4,194,304 bytes**
  no matter what's asked for (confirmed at 8, 16, and 32MB requests, all
  truncated to exactly 4MB) - `MAXIMUM_READ_SIZE` is already matched to a
  real device-enforced ceiling, not a self-imposed one.
- AFC also defines (but this library never calls) `SET_FS_BS` /
  `SET_SOCKET_BS` opcodes - legacy per-connection block-size negotiation.
  Both were invoked directly (`struct.pack('<Q', 0x800000)`, the
  conventional 8MB value) and both came back `INVALID_ARG` - modern iOS
  (26.4.2 here) has dropped them.
- With no way to raise the per-request cap, the next question was whether
  fewer/bigger *requested* sizes still help even though the device silently
  truncates each to 4MB anyway (e.g. does asking for less overhead per
  round trip matter): no measurable difference on a real 400MB read
  (37.3 vs. 37.5 vs. 37.5 MB/s for 4/8/16MB requested sizes, byte-identical
  via SHA256) - each nominal "bigger" request just costs the same number of
  underlying 4MB transfers, so there's nothing to save.

All three experiments converge on the same conclusion, from different
angles: the ceiling is the physical USB link, `usbmuxd`'s
single-channel-per-device scheduling, and the device's own fixed 4MB
read cap - not anything a client can negotiate, split, or parallelize its
way around. `pull_bulk` stays single-session, sequential per file, already
requesting exactly the size the device will actually honor - the
smallest-first ordering and live progress/ETA are what actually make large
transfers feel better, not any read-strategy change.

## Ephemeral open-cache

Double-click-to-open downloads into a `tempfile.TemporaryDirectory` shared
for the app's lifetime, so repeated opens of the same file skip re-downloading.
`ignore_cleanup_errors=True` means closing the app never raises even if a
file is still open elsewhere (e.g. its viewer app hasn't released it yet) —
but the app then checks what's left and shows a dialog naming exactly which
file and where, rather than claiming a clean exit it didn't actually have.

## Resource cleanup

Both `create_using_usbmux()`'s lockdown connection and `AfcService`'s own
separate connection (own socket, own background reader task) need explicit
closing — the latter only via `AfcService.aclose()`/`async with AfcService(...)`,
easy to miss since regular use doesn't require it. `afc_session()` wraps
both; verified leak-free with `python -W error::ResourceWarning`.

## Testing

Tests live at the real AFC seam against whatever iPhone is attached — no
mocking of the AFC protocol, since a hand-rolled mock would test the mock,
not the code. Pure logic (`icon_for`, `local_name_for`) gets ordinary unit
tests. Integration tests auto-skip (not fail) when no device is attached, or
when the specific condition being tested doesn't naturally exist on the
currently-scanned folders (e.g. no cross-folder filename collision or no video).

`AppTransferSelectionTest`
drives the actual Tk `App` class (real Treeview, real `selection_add`/
`selection_set`) but replaces `pull_bulk`/`fetch_preview_bytes` with fakes
that just capture their arguments. This isn't mocking AFC's protocol - it's
isolating one real seam (does the UI correctly translate a multi-row
selection into transfer arguments?) from another already covered elsewhere
(does `pull_bulk` itself work?), so it runs fast and without a device,
which is appropriate here since the thing being tested is Tk's selection
state and this app's own wiring, not anything AFC-specific.

The regression checks also force garbage collection while a Tk transfer is
waiting and make one file read stop responding. They verify that the transfer
task survives, the next session resumes at the correct offset, and the bytes
on disk match the source.

The preview checks use the largest video in the two scanned folders and
exercise rapid selection, cancellation and cache reuse in the real Tk list.
