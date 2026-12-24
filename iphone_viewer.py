"""Minimal iPhone DCIM viewer: watches for USB-connected Apple devices (event-driven,
no polling) and lists recent photos/videos with a click-to-preview / double-click-to-open
workflow. Cross-platform (Windows/macOS/Linux) - see README for per-OS prerequisites.

Run:  python iphone_viewer.py
"""
import asyncio
import io
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from collections import OrderedDict, deque
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import datetime
from itertools import islice
from tkinter import filedialog, messagebox, ttk
from typing import NamedTuple

import av
from PIL import Image, ImageOps, ImageTk
from pymobiledevice3.exceptions import (
    AfcException, BadDevError, ConnectionFailedError, ConnectionTerminatedError,
    DeviceNotFoundError, NoDeviceConnectedError,
)
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.afc import AfcError, AfcService, MAXIMUM_READ_SIZE
from pymobiledevice3.usbmux import create_mux

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass  # HEIC preview just won't decode; everything else still works

VIDEO_EXT = {'.mov', '.mp4'}
IMAGE_EXT = {'.avif', '.heic', '.heif', '.jpg', '.jpeg', '.png', '.webp'}
INITIAL_FOLDERS = 2  # newest N DCIM/xxxAPPLE folders scanned per connect/rescan
PREVIEW_MAX_PX = 360
PREVIEW_DELAY_MS = 100
PREVIEW_TIMEOUT = 6  # seconds for a cover or photo preview
PREVIEW_CACHE_SIZE = 32
VIDEO_PREVIEW_READ_LIMIT = 32 * 1024**2
MOTION_SECONDS = 1.25
MOTION_FPS = 8
MOTION_START_MS = 1000
PLAY_BUTTON_BG = '#172436'
PLAY_BUTTON_HOVER = '#095BB6'
TRANSFER_DEST_DIR = os.path.join(os.path.expanduser('~'), 'Downloads', 'iPhone Transfer')
TRANSFER_IO_TIMEOUT = 12  # seconds for one phone request, independent of file size
TRANSFER_RETRIES = 2

ui_queue: 'queue.Queue' = queue.Queue()


def icon_for(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    if ext in VIDEO_EXT:
        return '\U0001F3A5'  # video camera
    if ext in IMAGE_EXT:
        return '\U0001F4F7'  # camera
    return '\U0001F4C4'  # page


def local_name_for(remote_path: str) -> str:
    """Folder-prefixed so files from different DCIM/xxxAPPLE folders never collide - iOS
    resets its IMG_#### counter per folder, so plain basenames collide constantly once
    more than one folder is involved (e.g. via "Load older" or a wide multi-select)."""
    parts = remote_path.split('/')
    folder = parts[2] if len(parts) >= 3 else ''
    basename = os.path.basename(remote_path)
    return f'{folder}_{basename}' if folder else basename


def open_file_external(path: str):
    """Open a local file with the OS default handler, cross-platform."""
    if sys.platform == 'win32':
        os.startfile(path)  # noqa: S606 - user-initiated open of their own file
    elif sys.platform == 'darwin':
        subprocess.run(['open', path], check=False)
    else:
        subprocess.run(['xdg-open', path], check=False)


def set_window_icon(root: tk.Tk):
    # sys._MEIPASS is where PyInstaller's onefile build actually extracts bundled
    # data at runtime - __file__ alone resolves inside that temp extraction dir
    # too, but data files only end up there if explicitly bundled (--add-data);
    # icon.ico/icon.png weren't, so this silently no-ops in a packaged build
    # unless BUILD.md's --add-data flags are used (see below).
    here = getattr(sys, '_MEIPASS', None) or os.path.dirname(os.path.abspath(__file__))
    try:
        if sys.platform == 'win32':
            root.iconbitmap(os.path.join(here, 'icon.ico'))
        else:
            root.iconphoto(True, tk.PhotoImage(file=os.path.join(here, 'icon.png')))
    except tk.TclError:
        pass  # icon files missing - not worth failing app startup over


@asynccontextmanager
async def afc_session(serial=None):
    """Every call site was opening a lockdown connection and never closing it, and
    AfcService itself opens a *second*, separate connection (own socket + a background
    reader task) that's only released via `aclose()`/`async with` - never called before.
    Both showed up as ResourceWarning: unclosed socket. This closes both, always."""
    lockdown = await create_using_usbmux(serial=serial)
    try:
        async with AfcService(lockdown) as afc:
            yield lockdown, afc
    finally:
        await lockdown.close()


async def scan_recent(afc: AfcService, folder_count: int):
    folders = await afc.listdir('/DCIM')
    folders = sorted((f for f in folders if not f.startswith('.')), reverse=True)[:folder_count]

    sem = asyncio.Semaphore(8)

    async def stat_one(path):
        async with sem:
            try:
                info = await afc.stat(path)
                return path, info.get('st_mtime'), info.get('st_size')
            except Exception:
                return None

    tasks = []
    for folder in folders:
        folder_path = f'/DCIM/{folder}'
        try:
            entries = await afc.listdir(folder_path)
        except Exception:
            continue
        tasks.extend(stat_one(f'{folder_path}/{e}') for e in entries)

    results = [r for r in await asyncio.gather(*tasks) if r]
    results.sort(key=lambda r: r[1] or datetime.min, reverse=True)
    return results


async def handle_connected(mux_device, folder_count: int) -> bool:
    ui_queue.put(('connecting', mux_device.serial))
    try:
        async with afc_session(serial=mux_device.serial) as (lockdown, afc):
            name = lockdown.short_info.get('DeviceName', mux_device.serial)
            ui_queue.put(('connected', name))
            files = await scan_recent(afc, folder_count)
            ui_queue.put(('files', files))
        return True
    except Exception as e:
        ui_queue.put(('error', f'{e}  (unlock the phone and tap Trust if prompted)'))
        return False


async def device_watch_loop(state: dict):
    """Event-driven: blocks on usbmuxd's Listen socket, no polling."""
    while True:
        try:
            mux = await create_mux()
            await mux.listen()
            connected_serial = None
            last_ok = False
            while True:
                await mux.receive_device_state_update()
                devices = mux.devices
                if not devices:
                    if connected_serial is not None:
                        connected_serial = None
                        ui_queue.put(('disconnected', None))
                    continue
                dev = devices[0]
                if dev.serial != connected_serial or not last_ok:
                    connected_serial = dev.serial
                    last_ok = await handle_connected(dev, state['folder_count'])
        except Exception as e:
            ui_queue.put(('error', f'usbmuxd connection lost: {e}'))
            await asyncio.sleep(3)


async def fetch_preview_bytes(remote_path: str) -> bytes:
    """Read a file straight into memory - never touches local disk."""
    async with afc_session() as (_, afc):
        return await afc.get_file_contents(remote_path)


class PhoneVideo:
    """Seekable input for PyAV. Decode in a worker and read from AFC on its loop."""

    def __init__(self, afc, handle, size):
        self.afc = afc
        self.handle = handle
        self.size = size
        self.loop = asyncio.get_running_loop()
        self.position = 0
        self.phone_position = 0
        self.bytes_read = 0
        self.stopping = threading.Event()
        self.pending_read = None

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=os.SEEK_SET):
        origin = {os.SEEK_SET: 0, os.SEEK_CUR: self.position, os.SEEK_END: self.size}[whence]
        position = origin + offset
        if position < 0:
            raise OSError('Invalid video seek position')
        self.position = position
        return position

    async def read_at(self, position, length):
        if position != self.phone_position:
            await self.afc.fseek(self.handle, position)
        chunk = await self.afc.fread(self.handle, length)
        if len(chunk) != length:
            raise OSError('The video ended early')
        self.phone_position = position + length
        return chunk

    def read(self, length):
        length = min(length, self.size - self.position, MAXIMUM_READ_SIZE)
        if length <= 0 or self.stopping.is_set():
            return b''
        # ponytail: bound reads for a still. Revisit the budget if real movie indexes hit it.
        if self.bytes_read + length > VIDEO_PREVIEW_READ_LIMIT:
            self.stopping.set()
            raise OSError('The video needs too much data for a quick preview')
        pending = asyncio.run_coroutine_threadsafe(self.read_at(self.position, length), self.loop)
        self.pending_read = pending
        try:
            if self.stopping.is_set():
                return b''
            chunk = pending.result(timeout=PREVIEW_TIMEOUT)
        finally:
            self.pending_read = None
            pending.cancel()
        self.position += len(chunk)
        self.bytes_read += len(chunk)
        return chunk

    def stop(self):
        self.stopping.set()
        pending = self.pending_read
        if pending is not None:
            pending.cancel()


class VideoCover(NamedTuple):
    image: Image.Image
    duration: float | None


def open_preview_video(source):
    # MOV/MP4 already index their tracks. Keep additional stream probing brief.
    return av.open(source, format='mov', buffer_size=128 * 1024, options={
        'enable_drefs': '0', 'probesize': '131072', 'analyzeduration': '100000', 'fpsprobesize': '0',
    })


def preview_video_stream(container):
    stream = next(iter(container.streams.video), None)
    if stream is None:
        raise ValueError('The file contains no video')
    return stream


def video_frame_image(frame):
    scale = min(1, PREVIEW_MAX_PX / max(frame.width, frame.height))
    image = frame.to_image(width=max(1, round(frame.width * scale)), height=max(1, round(frame.height * scale)))
    if frame.rotation:
        image = image.rotate(frame.rotation, expand=True)
        image.thumbnail((PREVIEW_MAX_PX, PREVIEW_MAX_PX))
    return image


def video_thumbnail(source):
    with open_preview_video(source) as container:
        stream = preview_video_stream(container)
        if container.duration is not None and container.duration > 0:
            duration = container.duration / av.time_base
        elif stream.duration is not None and stream.duration > 0 and stream.time_base:
            duration = float(stream.duration * stream.time_base)
        else:
            duration = None
        stream.codec_context.thread_count = 1
        cover = None
        for frame in islice(container.decode(stream), 4):
            image = video_frame_image(frame)
            if cover is None:
                cover = image
            # Some edited clips start with one or two black frames.
            if max(high for _, high in image.getextrema()) >= 9:
                return VideoCover(image, duration)
        if cover is None:
            raise ValueError('The file contains no readable frame')
        return VideoCover(cover, duration)


def stream_motion_frames(source, emit):
    with open_preview_video(source) as container:
        stream = preview_video_stream(container)
        for other in container.streams:
            if other.index != stream.index:
                other.discard = av.stream.Discard.all
        stream.codec_context.thread_count = min(6, os.cpu_count() or 1)
        stream.codec_context.thread_type = 'AUTO'
        rate = float(stream.average_rate or 30)
        start = None
        last_slot = -1
        for index, frame in enumerate(container.decode(stream)):
            if source.stopping.is_set():
                break
            timestamp = frame.time if frame.time is not None else index / rate
            if start is None:
                start = timestamp
            elapsed = timestamp - start
            if elapsed >= MOTION_SECONDS:
                break
            slot = int(elapsed * MOTION_FPS)
            if slot > last_slot:
                emit(slot, video_frame_image(frame))
                last_slot = slot


def photo_thumbnail(data):
    with Image.open(io.BytesIO(data)) as image:
        image.thumbnail((PREVIEW_MAX_PX, PREVIEW_MAX_PX))
        return ImageOps.exif_transpose(image)


async def decode_preview(decode, source, stop=None):
    worker = asyncio.create_task(asyncio.to_thread(decode, source))
    try:
        return await asyncio.shield(worker)
    except asyncio.CancelledError:
        if stop is not None:
            stop()
        # Wait for the decoder before releasing its AFC session or starting another preview.
        with suppress(Exception, asyncio.CancelledError):
            await worker
        raise


async def read_video_preview(remote_path, size, decode):
    """Decode from seekable reads. The session owns the remote handle."""
    async with afc_session() as (_, afc):
        if size is None:
            size = (await afc.stat(remote_path))['st_size']
        source = PhoneVideo(afc, await afc.fopen(remote_path), size)
        return await decode_preview(decode, source, source.stop)


async def fetch_video_preview(remote_path: str, size: int | None) -> VideoCover:
    return await read_video_preview(remote_path, size, video_thumbnail)


def video_duration_label(duration):
    if duration is None:
        return ''
    minutes, seconds = divmod(round(duration), 60)
    if minutes >= 60:
        hours, minutes = divmod(minutes, 60)
        return f'{hours}:{minutes:02d}:{seconds:02d}'
    return f'{minutes}:{seconds:02d}'


async def pull_and_open(remote_path: str, local_dir: str, expected_size):
    """Download to an ephemeral session-only folder (deleted when the app closes),
    then hand it to the OS default viewer - external apps need a real file path."""
    local_path = os.path.join(local_dir, local_name_for(remote_path))
    if not (os.path.exists(local_path) and os.path.getsize(local_path) == expected_size):
        async with afc_session() as (_, afc):
            await afc.pull(remote_path, local_path, progress_bar=False)
    open_file_external(local_path)


class TransferConnectionLost(Exception):
    """A phone request can be retried on a fresh connection."""


async def transfer_io(request):
    try:
        return await asyncio.wait_for(request, timeout=TRANSFER_IO_TIMEOUT)
    except (asyncio.TimeoutError, OSError, BadDevError, ConnectionFailedError,
            ConnectionTerminatedError, DeviceNotFoundError, NoDeviceConnectedError) as error:
        raise TransferConnectionLost from error
    except AfcException as error:
        if error.status in (AfcError.SERVICE_NOT_CONNECTED, AfcError.OP_TIMEOUT, AfcError.MUX_ERROR):
            raise TransferConnectionLost from error
        raise


async def copy_chunks(afc, remote_path, target, size, cancel_event, advance):
    offset = target.tell()
    if offset == size or cancel_event.is_set():
        return
    handle = await transfer_io(afc.fopen(remote_path))
    if offset:
        await transfer_io(afc.fseek(handle, offset))
    while offset < size and not cancel_event.is_set():
        length = min(MAXIMUM_READ_SIZE, size - offset)
        chunk = await transfer_io(afc.fread(handle, length))
        if len(chunk) != length:
            raise OSError(f'{local_name_for(remote_path)} ended early. Rescan and try again.')
        target.write(chunk)
        offset += len(chunk)
        advance(len(chunk))
    # On a read error the AFC session closes the handle. An extra CLOSE on the
    # failed connection could wait for another response and hide the read error.
    await transfer_io(afc.fclose(handle))


async def pull_bulk(items, dest_dir: str, cancel_event: threading.Event):
    """Copy smallest-first, using one AFC session at a time and atomic final names."""
    os.makedirs(dest_dir, exist_ok=True)
    items = sorted(items, key=lambda it: it[1] or 0)
    total_bytes = sum(size or 0 for _, size in items)
    bytes_done = 0
    completed = []
    interrupted_file = None
    start = time.monotonic()

    afc = serial = None
    async with AsyncExitStack() as sessions:
        for index, (remote_path, size) in enumerate(items, start=1):
            if cancel_event.is_set():
                break
            name = local_name_for(remote_path)
            local_path = os.path.join(dest_dir, name)

            def advance(count):
                nonlocal bytes_done
                bytes_done += count
                elapsed = time.monotonic() - start
                rate = bytes_done / elapsed if elapsed > 0 else 0
                eta = (total_bytes - bytes_done) / rate if rate > 0 else None
                ui_queue.put(('transfer_progress', (index, len(items), name, bytes_done, total_bytes, rate, eta)))

            if os.path.exists(local_path) and os.path.getsize(local_path) == size:
                completed.append(remote_path)
                advance(size)
                continue

            partial = tempfile.NamedTemporaryFile(dir=dest_dir, suffix='.partial', delete=False)
            identity = None
            try:
                with partial:
                    for attempt in range(TRANSFER_RETRIES + 1):
                        try:
                            if afc is None:
                                lockdown, afc = await transfer_io(sessions.enter_async_context(afc_session(serial)))
                                serial = lockdown.identifier
                            info = await transfer_io(afc.stat(remote_path))
                            current = (info['st_size'], info.get('st_mtime'), info.get('st_birthtime'))
                            if size is None:
                                size = current[0]
                                total_bytes += size
                            if size != current[0] or (identity is not None and identity != current):
                                raise OSError(f'{name} changed on the iPhone. Rescan and try again.')
                            identity = current
                            await copy_chunks(afc, remote_path, partial, size, cancel_event, advance)
                            break
                        except TransferConnectionLost as error:
                            await sessions.aclose()
                            afc = None
                            if cancel_event.is_set():
                                break
                            if attempt == TRANSFER_RETRIES:
                                raise OSError(f'Lost the iPhone connection while copying {name}. '
                                              'Check the cable and try again.') from error
                            ui_queue.put(('transfer_retry', name))
                            await asyncio.sleep(0.25)
                            if cancel_event.is_set():
                                break
                    copied = partial.tell()
                if copied != size:
                    interrupted_file = name
                    break
                os.replace(partial.name, local_path)
                completed.append(remote_path)
                if size == 0:
                    advance(0)
            finally:
                with suppress(FileNotFoundError):
                    os.remove(partial.name)

    return {
        'dest_dir': dest_dir,
        'completed': completed,
        'cancelled': cancel_event.is_set(),
        'interrupted_file': interrupted_file,
    }


class App:
    def __init__(self, root, loop, state):
        self.root = root
        self.loop = loop
        self.state = state
        self.row_to_remote = {}
        self.row_to_size = {}
        self.row_to_mtime = {}
        self.preview_key = None
        self.preview_timer = None
        self.preview_future = None
        self.preview_lock = asyncio.Lock()
        self.preview_cache = OrderedDict()
        self.preview_bitmap = None
        self.current_preview_image = None  # keep a ref so Tk doesn't GC it
        self.motion_token = None
        self.motion_future = None
        self.motion_timer = None
        self.motion_started = None
        self.motion_frames = deque()
        self.open_tempdir = tempfile.TemporaryDirectory(prefix='iphone_viewer_', ignore_cleanup_errors=True)
        self.transfer_dest = TRANSFER_DEST_DIR
        self.cancel_event = None
        self.transfer_future = None

        root.title('iPhone Recent Files')
        root.geometry('980x460')
        root.protocol('WM_DELETE_WINDOW', self.on_close)
        set_window_icon(root)

        top = ttk.Frame(root, padding=6)
        top.pack(fill=tk.X)
        self.status_var = tk.StringVar(value='Waiting for device...')
        ttk.Label(top, textvariable=self.status_var).pack(side=tk.LEFT)
        ttk.Button(top, text='Rescan', command=self.rescan).pack(side=tk.RIGHT)
        ttk.Button(top, text='Load older', command=self.load_older).pack(side=tk.RIGHT, padx=4)

        transfer_row = ttk.Frame(root, padding=(6, 0))
        transfer_row.pack(fill=tk.X)
        self.transfer_btn = ttk.Button(transfer_row, text='Transfer selected', command=self.transfer_selected)
        self.transfer_btn.pack(side=tk.LEFT)
        self.cancel_btn = ttk.Button(transfer_row, text='Cancel', command=self.cancel_transfer, state=tk.DISABLED)
        self.cancel_btn.pack(side=tk.LEFT, padx=4)
        self.progress = ttk.Progressbar(transfer_row, mode='determinate', maximum=100, length=200)
        self.progress.pack(side=tk.LEFT, padx=8)
        self.dest_var = tk.StringVar(value=f'To: {self.transfer_dest}')
        ttk.Label(transfer_row, textvariable=self.dest_var).pack(side=tk.LEFT, padx=8)
        self.change_dest_btn = ttk.Button(transfer_row, text='Change...', command=self.choose_destination)
        self.change_dest_btn.pack(side=tk.LEFT)

        body = ttk.Frame(root)
        body.pack(fill=tk.BOTH, expand=True, padx=6, pady=(0, 6))

        list_frame = ttk.Frame(body)
        list_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        cols = ('name', 'date', 'size', 'folder')
        # extended = native ctrl/shift-click multi-select, no extra wiring needed
        self.tree = ttk.Treeview(list_frame, columns=cols, show='headings', selectmode='extended')
        for c, w in zip(cols, (280, 150, 80, 90)):
            self.tree.heading(c, text=c.capitalize())
            self.tree.column(c, width=w, anchor=tk.W)
        vsb = ttk.Scrollbar(list_frame, orient=tk.VERTICAL, command=self.tree.yview)
        self.tree.configure(yscrollcommand=vsb.set)
        self.tree.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        vsb.pack(side=tk.LEFT, fill=tk.Y)
        self.tree.bind('<<TreeviewSelect>>', self.on_select)
        self.tree.bind('<Double-1>', self.on_double_click)

        self.preview_pane = ttk.Frame(body, width=PREVIEW_MAX_PX)
        self.preview_pane.pack(side=tk.LEFT, fill=tk.Y, padx=10)
        self.preview_pane.pack_propagate(False)
        preview_content = ttk.Frame(self.preview_pane)
        preview_content.pack(expand=True)
        self.preview_label = ttk.Label(preview_content, anchor=tk.CENTER, justify=tk.CENTER,
                                        wraplength=PREVIEW_MAX_PX)
        self.preview_label.pack(fill=tk.BOTH, expand=True)
        self.video_duration = ttk.Label(preview_content, padding=(0, 5, 0, 0))
        self.play_button = tk.Button(
            self.preview_label, text='▶', command=self.toggle_motion, font=('Segoe UI Symbol', 18),
            background=PLAY_BUTTON_BG, activebackground=PLAY_BUTTON_HOVER,
            foreground='white', activeforeground='white',
            highlightthickness=2, highlightbackground='white', highlightcolor='#40A7FF',
            borderwidth=0, padx=0, pady=0,
        )
        self.play_button.bind('<Enter>', lambda _: self.highlight_play_button(True))
        self.play_button.bind('<Leave>', lambda _: self.highlight_play_button(False))
        self.play_button.bind('<Return>', lambda _: self.play_button.invoke())
        self.preview_pane.bind('<Configure>', lambda _: self.draw_preview_image())

        ttk.Label(
            root,
            text='Click a photo or video to preview it. Double-click '
                 'a file to open it - that copy is deleted when you close this app. '
                 'Ctrl/Shift-click to select several, then "Transfer selected" to save them '
                 'permanently to the destination shown above.',
            padding=(6, 0), wraplength=960,
        ).pack(anchor=tk.W)

        self.queue_timer = self.root.after(75, self.drain_queue)

    def on_close(self):
        self.stop_preview()
        self.root.after_cancel(self.queue_timer)
        self.open_tempdir.cleanup()  # ignore_cleanup_errors=True: never raises
        leftover = []
        if os.path.exists(self.open_tempdir.name):
            leftover = os.listdir(self.open_tempdir.name)
        if leftover:
            messagebox.showwarning(
                'Files still open',
                'These files are still open in another app, so they could not be removed:\n\n'
                + '\n'.join(leftover)
                + f'\n\nThey remain at:\n{self.open_tempdir.name}\n\n'
                  'Close whatever app is viewing them, then delete that folder manually.',
            )
        self.root.destroy()

    def rescan(self):
        self.status_var.set('Rescanning...')
        asyncio.run_coroutine_threadsafe(self._rescan_current(), self.loop)

    async def _rescan_current(self):
        try:
            async with afc_session() as (_, afc):
                files = await scan_recent(afc, self.state['folder_count'])
            ui_queue.put(('files', files))
        except Exception as e:
            ui_queue.put(('error', str(e)))

    def load_older(self):
        self.state['folder_count'] += 2
        self.rescan()

    def on_select(self, _event):
        sel = self.tree.selection()
        focus = self.tree.focus()
        item = focus if focus in sel else next(iter(sel), None)
        path = self.row_to_remote.get(item)
        key = (path, self.row_to_size.get(item), self.row_to_mtime.get(item)) if path else None
        if key == self.preview_key:
            return
        self.stop_preview()
        self.preview_key = key
        if key is None:
            self.show_text_preview('')
            return
        preview = self.preview_cache.get(key)
        if preview is not None:
            self.preview_cache.move_to_end(key)
            self.show_preview(preview)
            return
        ext = os.path.splitext(path)[1].lower()
        if ext == '.aae':
            self.show_text_preview(f'{os.path.basename(path)}\n\nPhoto edits file. Select the matching photo to preview.')
        elif ext in IMAGE_EXT or ext in VIDEO_EXT:
            self.show_text_preview(self.preview_message(key, 'Loading preview…'))
            self.preview_timer = self.root.after(PREVIEW_DELAY_MS, self.start_preview, key)
        else:
            self.show_text_preview(os.path.basename(path))

    def stop_preview(self):
        self.stop_motion()
        self.play_button.place_forget()
        self.highlight_play_button(False)
        self.video_duration.pack_forget()
        if self.preview_timer is not None:
            self.root.after_cancel(self.preview_timer)
            self.preview_timer = None
        if self.preview_future is not None:
            self.preview_future.cancel()
            self.preview_future = None
        self.preview_key = None

    def start_preview(self, key):
        self.preview_timer = None
        path, size, _ = key
        self.preview_future = asyncio.run_coroutine_threadsafe(self.load_preview(path, size), self.loop)
        self.preview_future.add_done_callback(lambda future: ui_queue.put(('preview', (key, future))))

    async def load_preview(self, path, size):
        async def thumbnail():
            if os.path.splitext(path)[1].lower() in VIDEO_EXT:
                return await fetch_video_preview(path, size)
            return await decode_preview(photo_thumbnail, await fetch_preview_bytes(path))

        async with self.preview_lock:
            return await asyncio.wait_for(thumbnail(), timeout=PREVIEW_TIMEOUT)

    def finish_preview(self, key, future):
        if future is not self.preview_future:
            return  # a newer selection owns the preview pane
        self.preview_future = None
        try:
            preview = future.result()
        except asyncio.TimeoutError:
            self.show_text_preview(self.preview_message(key, 'Preview timed out. Double-click to open.'))
        except Exception:
            self.show_text_preview(self.preview_message(key, 'Could not read the preview. Double-click to open.'))
        else:
            self.preview_cache[key] = preview
            if len(self.preview_cache) > PREVIEW_CACHE_SIZE:
                self.preview_cache.popitem(last=False)
            self.show_preview(preview)

    @staticmethod
    def preview_message(key, message):
        path, size, _ = key
        size_text = f'\n{size / 1_000_000:.1f} MB' if size else ''
        return f'{icon_for(path)}\n{os.path.basename(path)}{size_text}\n\n{message}'

    def set_play_enabled(self, enabled):
        self.play_button.configure(state=tk.NORMAL if enabled else tk.DISABLED, cursor='hand2' if enabled else '')
        if not enabled:
            self.highlight_play_button(False)

    def highlight_play_button(self, hovered):
        hovered = hovered and self.play_button.cget('state') != tk.DISABLED
        self.play_button.configure(background=PLAY_BUTTON_HOVER if hovered else PLAY_BUTTON_BG)

    def show_preview(self, preview):
        if isinstance(preview, VideoCover):
            if preview.duration is not None:
                self.video_duration.configure(text=video_duration_label(preview.duration))
                self.video_duration.pack(side=tk.BOTTOM, before=self.preview_label)
            self.set_play_enabled(self.cancel_event is None)
            self.play_button.place(relx=0.5, rely=0.5, anchor=tk.CENTER, width=48, height=48)
            preview = preview.image
        self.show_image_preview(preview)

    def toggle_motion(self):
        if self.motion_token is not None:
            self.stop_motion(restore=True)
            return
        cover = self.preview_cache.get(self.preview_key)
        if not isinstance(cover, VideoCover) or self.cancel_event is not None:
            return
        path, size, _ = self.preview_key
        token = self.motion_token = object()
        self.play_button.configure(text='■')

        def emit(slot, image):
            ui_queue.put(('motion_frame', (token, slot, image)))

        async def play():
            async with self.preview_lock:
                return await asyncio.wait_for(
                    read_video_preview(path, size, lambda source: stream_motion_frames(source, emit)),
                    timeout=PREVIEW_TIMEOUT,
                )

        self.motion_future = asyncio.run_coroutine_threadsafe(play(), self.loop)
        self.motion_future.add_done_callback(lambda future: ui_queue.put(('motion_finished', (token, future))))
        self.motion_timer = self.root.after(MOTION_START_MS, self.motion_unavailable)

    def stop_motion(self, restore=False):
        if self.motion_token is None:
            return
        self.motion_token = None
        if self.motion_timer is not None:
            self.root.after_cancel(self.motion_timer)
            self.motion_timer = None
        if self.motion_future is not None:
            self.motion_future.cancel()
            self.motion_future = None
        self.motion_frames.clear()
        self.motion_started = None
        self.play_button.configure(text='▶')
        if restore:
            self.show_preview(self.preview_cache[self.preview_key])

    def motion_unavailable(self):
        self.stop_motion(restore=True)
        self.status_var.set('Short preview unavailable for this video.')

    def receive_motion_frame(self, token, slot, image):
        if token is not self.motion_token:
            return
        self.motion_frames.append((slot, image))
        if self.motion_started is None and len(self.motion_frames) >= 2:
            self.root.after_cancel(self.motion_timer)
            # The cover is already on screen. Show the first moving frame as soon as it is ready.
            self.motion_started = time.monotonic() - self.motion_frames[1][0] / MOTION_FPS
            self.advance_motion()

    def advance_motion(self):
        self.motion_timer = None
        elapsed = time.monotonic() - self.motion_started
        if elapsed >= MOTION_SECONDS:
            self.stop_motion(restore=True)
            return
        image = None
        while self.motion_frames and self.motion_frames[0][0] <= elapsed * MOTION_FPS:
            slot, frame = self.motion_frames.popleft()
            if slot:
                image = frame
        if image is not None:
            self.show_image_preview(image)
        self.motion_timer = self.root.after(25, self.advance_motion)

    def finish_motion(self, token, future):
        if token is not self.motion_token:
            return
        self.motion_future = None
        try:
            future.result()
        except Exception:
            self.motion_unavailable()
        else:
            if self.motion_started is None:
                self.motion_unavailable()

    def show_image_preview(self, image):
        self.preview_bitmap = image
        self.draw_preview_image()

    def draw_preview_image(self):
        image = self.preview_bitmap
        if image is None:
            return
        width = self.preview_pane.winfo_width()
        height = self.preview_pane.winfo_height()
        if self.video_duration.winfo_manager():
            height -= self.video_duration.winfo_reqheight()
        if min(width, height) > 1 and (image.width > width or image.height > height):
            image = image.copy()
            image.thumbnail((width, height))
        photo = ImageTk.PhotoImage(image)
        self.current_preview_image = photo
        self.preview_label.configure(image=photo, text='')

    def show_text_preview(self, text: str):
        self.preview_bitmap = None
        self.current_preview_image = None
        self.preview_label.configure(image='', text=text)

    def on_double_click(self, _event):
        sel = self.tree.selection()
        if not sel:
            return
        item = sel[0]
        remote_path = self.row_to_remote.get(item)
        size = self.row_to_size.get(item)
        if not remote_path:
            return
        self.status_var.set(f'Opening {os.path.basename(remote_path)}...')
        asyncio.run_coroutine_threadsafe(
            pull_and_open(remote_path, self.open_tempdir.name, size), self.loop
        )

    def choose_destination(self):
        chosen = filedialog.askdirectory(initialdir=self.transfer_dest, title='Choose transfer destination')
        if chosen:
            self.transfer_dest = chosen
            self.dest_var.set(f'To: {self.transfer_dest}')

    def transfer_selected(self):
        if self.cancel_event is not None:
            # a transfer is already running - starting another would silently orphan
            # the first one's cancel_event (Cancel would only reach whichever transfer
            # started last) and interleave both transfers' progress in the status bar
            self.status_var.set('A transfer is already running - wait for it to finish or cancel it first.')
            return
        sel = self.tree.selection()
        if not sel:
            self.status_var.set('No files selected - ctrl/shift-click rows first.')
            return
        self.stop_motion(restore=True)
        items = [(self.row_to_remote[i], self.row_to_size[i]) for i in sel if i in self.row_to_remote]
        self.cancel_event = threading.Event()
        self.transfer_btn.configure(state=tk.DISABLED)
        self.change_dest_btn.configure(state=tk.DISABLED)
        self.set_play_enabled(False)
        self.cancel_btn.configure(state=tk.NORMAL)
        self.progress['value'] = 0
        self.status_var.set(f'Transferring 0/{len(items)}...')
        # Keep the task alive even if the phone's connection stops owning its waiter.
        self.transfer_future = asyncio.run_coroutine_threadsafe(
            pull_bulk(items, self.transfer_dest, self.cancel_event), self.loop
        )
        self.transfer_future.add_done_callback(lambda f: ui_queue.put(('transfer_complete', f)))

    def cancel_transfer(self):
        if self.cancel_event is not None:
            self.cancel_event.set()
            self.status_var.set('Cancelling - finishing current chunk...')

    def populate(self, files):
        self.stop_preview()
        self.show_text_preview('')
        self.tree.delete(*self.tree.get_children())
        self.row_to_remote.clear()
        self.row_to_size.clear()
        self.row_to_mtime.clear()
        for path, mtime, size in files:
            name = f'{icon_for(path)} {os.path.basename(path)}'
            folder = path.split('/')[2] if path.count('/') >= 2 else ''
            size_mb = f'{(size or 0) / 1_000_000:.1f} MB'
            date_str = str(mtime)[:19] if mtime else ''
            row = self.tree.insert('', tk.END, values=(name, date_str, size_mb, folder))
            self.row_to_remote[row] = path
            self.row_to_size[row] = size
            self.row_to_mtime[row] = mtime

    def drain_queue(self):
        try:
            while True:
                kind, payload = ui_queue.get_nowait()
                if kind == 'connecting':
                    self.stop_preview()
                    self.preview_cache.clear()
                    self.show_text_preview('')
                    self.status_var.set(f'Connecting to {payload}...')
                elif kind == 'connected':
                    self.status_var.set(f'Connected: {payload} - scanning...')
                elif kind == 'files':
                    self.populate(payload)
                    self.status_var.set(f'{len(payload)} files (newest {self.state["folder_count"]} folders)')
                elif kind == 'disconnected':
                    self.status_var.set('Waiting for device...')
                    self.preview_cache.clear()
                    self.populate([])
                elif kind == 'error':
                    self.status_var.set(f'Error: {payload}')
                elif kind == 'preview':
                    self.finish_preview(*payload)
                elif kind == 'motion_frame':
                    self.receive_motion_frame(*payload)
                elif kind == 'motion_finished':
                    self.finish_motion(*payload)
                elif kind == 'transfer_progress':
                    index, total, name, bytes_done, total_bytes, rate, eta = payload
                    pct = (bytes_done / total_bytes * 100) if total_bytes else 100
                    self.progress['value'] = pct
                    eta_str = f', ETA {eta:.0f}s' if eta is not None else ''
                    self.status_var.set(
                        f'Transferring {name} ({index}/{total}) - '
                        f'{bytes_done / 1_000_000:.0f} / {total_bytes / 1_000_000:.0f} MB '
                        f'({pct:.0f}%) - {rate / 1_000_000:.1f} MB/s{eta_str}'
                    )
                elif kind == 'transfer_retry':
                    self.status_var.set(f'Phone connection interrupted. Reconnecting to finish {payload}...')
                elif kind == 'transfer_complete':
                    fut = payload
                    self.cancel_btn.configure(state=tk.DISABLED)
                    self.transfer_btn.configure(state=tk.NORMAL)
                    self.change_dest_btn.configure(state=tk.NORMAL)
                    self.cancel_event = None
                    if isinstance(self.preview_cache.get(self.preview_key), VideoCover):
                        self.set_play_enabled(True)
                    self.transfer_future = None
                    try:
                        result = fut.result()
                        n = len(result['completed'])
                        if result['cancelled']:
                            stopped_on = (f' (stopped partway through {result["interrupted_file"]})'
                                          if result['interrupted_file'] else '')
                            self.status_var.set(
                                f'Cancelled - {n} file(s) already saved to {result["dest_dir"]}, '
                                f'rest skipped{stopped_on}.'
                            )
                        else:
                            self.status_var.set(f'Transferred {n} file(s) to {result["dest_dir"]}')
                        self.progress['value'] = 0
                    except Exception as e:
                        self.status_var.set(f'Transfer failed: {e}')
                        self.progress['value'] = 0
        except queue.Empty:
            pass
        self.queue_timer = self.root.after(75, self.drain_queue)


def main():
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()

    state = {'folder_count': INITIAL_FOLDERS}
    asyncio.run_coroutine_threadsafe(device_watch_loop(state), loop)

    root = tk.Tk()
    App(root, loop, state)
    root.mainloop()


if __name__ == '__main__':
    main()
