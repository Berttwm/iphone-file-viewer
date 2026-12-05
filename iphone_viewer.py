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
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from datetime import datetime
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk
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
IMAGE_EXT = {'.heic', '.jpg', '.jpeg', '.png'}
INITIAL_FOLDERS = 2  # newest N DCIM/xxxAPPLE folders scanned per connect/rescan
PREVIEW_MAX_PX = 360
TRANSFER_DEST_DIR = os.path.join(os.path.expanduser('~'), 'Downloads', 'iPhone Transfer')
VIDEO_PREVIEW_MAX_BYTES = 250_000_000  # see fetch_video_frame_bytes for why this exists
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


async def fetch_video_frame_bytes(remote_path: str, local_dir: str, size: int) -> bytes:
    """Downloads the full video into the shared ephemeral cache (the same one
    double-click-open uses - a preview pre-warms it for a later open, and a later
    open skips re-downloading a file already fetched for its preview), then asks
    ffmpeg for one frame.

    Unlike photos, this can't stay memory-only: iPhone-recorded videos put their
    moov atom (the index ffmpeg needs first) at the END of the file, not the start,
    so there's no cheap prefix to fetch - confirmed by testing, and a from-scratch
    HTTP range-proxy to stream only the needed bytes was tried and rejected (it
    crashed under real ffmpeg retry behavior; too fragile to trust for a preview
    thumbnail). Capped at VIDEO_PREVIEW_MAX_BYTES so a multi-GB clip can't turn a
    single click into a multi-minute wait - callers should check the size themselves
    and skip calling this at all above the cap.
    """
    local_path = os.path.join(local_dir, local_name_for(remote_path))
    if not (os.path.exists(local_path) and os.path.getsize(local_path) == size):
        async with afc_session() as (_, afc):
            await afc.pull(remote_path, local_path, progress_bar=False)

    frame_path = local_path + '.frame.jpg'
    proc = await asyncio.create_subprocess_exec(
        'ffmpeg', '-y', '-i', local_path, '-frames:v', '1', frame_path,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
    )
    _, stderr = await proc.communicate()
    if proc.returncode != 0 or not os.path.exists(frame_path):
        raise RuntimeError(f'ffmpeg could not extract a frame: {stderr.decode(errors="replace")[-300:]}')
    try:
        with open(frame_path, 'rb') as f:
            return f.read()
    finally:
        os.remove(frame_path)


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
        self.preview_request_id = 0
        self.current_preview_image = None  # keep a ref so Tk doesn't GC it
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

        preview_frame = ttk.Frame(body, width=PREVIEW_MAX_PX + 20, padding=(10, 0))
        preview_frame.pack(side=tk.LEFT, fill=tk.Y)
        preview_frame.pack_propagate(False)
        self.preview_label = ttk.Label(preview_frame, anchor=tk.CENTER, justify=tk.CENTER,
                                        wraplength=PREVIEW_MAX_PX)
        self.preview_label.pack(fill=tk.BOTH, expand=True)

        ttk.Label(
            root,
            text='Click a photo to preview it in memory (nothing saved to disk). Double-click '
                 'a file to open it - that copy is deleted when you close this app. '
                 'Ctrl/Shift-click to select several, then "Transfer selected" to save them '
                 'permanently to the destination shown above.',
            padding=(6, 0), wraplength=960,
        ).pack(anchor=tk.W)

        self.root.after(150, self.drain_queue)

    def on_close(self):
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
        if not sel:
            return
        item = sel[0]
        remote_path = self.row_to_remote.get(item)
        if not remote_path:
            return
        self.preview_request_id += 1
        req_id = self.preview_request_id
        ext = os.path.splitext(remote_path)[1].lower()
        name = os.path.basename(remote_path)

        if ext in IMAGE_EXT:
            self.show_text_preview(f'Loading preview...\n{name}')
            fut = asyncio.run_coroutine_threadsafe(fetch_preview_bytes(remote_path), self.loop)
            fut.add_done_callback(lambda f, rid=req_id: self._on_preview_bytes(rid, f))
        elif ext in VIDEO_EXT:
            size = self.row_to_size.get(item) or 0
            mtime = self.row_to_mtime.get(item)
            if 0 < size <= VIDEO_PREVIEW_MAX_BYTES:
                self.show_text_preview(f'Extracting frame...\n{name}')
                fut = asyncio.run_coroutine_threadsafe(
                    fetch_video_frame_bytes(remote_path, self.open_tempdir.name, size), self.loop
                )
                fallback = (f'{icon_for(remote_path)}\n{name}\n{mtime}\n{size / 1_000_000:.1f} MB\n\n'
                            f'(no frame preview: {{reason}})')
                fut.add_done_callback(lambda f, rid=req_id: self._on_preview_bytes(rid, f, fallback))
            else:
                cap_mb = VIDEO_PREVIEW_MAX_BYTES / 1_000_000
                self.show_text_preview(
                    f'{icon_for(remote_path)}\n{name}\n{mtime}\n{size / 1_000_000:.1f} MB\n\n'
                    f'(too large for a frame preview - {cap_mb:.0f}MB cap; double-click to open)'
                )
        else:
            self.show_text_preview(name)

    def _on_preview_bytes(self, req_id, fut, fallback_text=None):
        if req_id != self.preview_request_id:
            return  # selection moved on before this arrived; discard
        try:
            data = fut.result()
        except Exception as e:
            text = fallback_text.format(reason=e) if fallback_text else f'Preview failed:\n{e}'
            self.root.after(0, lambda: self.show_text_preview(text))
            return
        self.root.after(0, lambda: self._render_image_preview(req_id, data))

    def _render_image_preview(self, req_id, data: bytes):
        if req_id != self.preview_request_id:
            return
        try:
            img = Image.open(io.BytesIO(data))
            img.thumbnail((PREVIEW_MAX_PX, PREVIEW_MAX_PX))
            photo = ImageTk.PhotoImage(img)
        except Exception as e:
            self.show_text_preview(f'Cannot decode preview:\n{e}')
            return
        self.current_preview_image = photo
        self.preview_label.configure(image=photo, text='')

    def show_text_preview(self, text: str):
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
        items = [(self.row_to_remote[i], self.row_to_size[i]) for i in sel if i in self.row_to_remote]
        self.cancel_event = threading.Event()
        self.transfer_btn.configure(state=tk.DISABLED)
        self.change_dest_btn.configure(state=tk.DISABLED)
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
                    self.status_var.set(f'Connecting to {payload}...')
                elif kind == 'connected':
                    self.status_var.set(f'Connected: {payload} - scanning...')
                elif kind == 'files':
                    self.populate(payload)
                    self.status_var.set(f'{len(payload)} files (newest {self.state["folder_count"]} folders)')
                elif kind == 'disconnected':
                    self.status_var.set('Waiting for device...')
                    self.tree.delete(*self.tree.get_children())
                    self.show_text_preview('')
                elif kind == 'error':
                    self.status_var.set(f'Error: {payload}')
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
        self.root.after(150, self.drain_queue)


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
