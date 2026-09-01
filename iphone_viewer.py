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
import tkinter as tk
from datetime import datetime
from tkinter import ttk

from PIL import Image, ImageTk
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.afc import AfcService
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

ui_queue: 'queue.Queue' = queue.Queue()


def icon_for(name: str) -> str:
    ext = os.path.splitext(name)[1].lower()
    if ext in VIDEO_EXT:
        return '\U0001F3A5'  # video camera
    if ext in IMAGE_EXT:
        return '\U0001F4F7'  # camera
    return '\U0001F4C4'  # page


def open_file_external(path: str):
    """Open a local file with the OS default handler, cross-platform."""
    if sys.platform == 'win32':
        os.startfile(path)  # noqa: S606 - user-initiated open of their own file
    elif sys.platform == 'darwin':
        subprocess.run(['open', path], check=False)
    else:
        subprocess.run(['xdg-open', path], check=False)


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
        lockdown = await create_using_usbmux(serial=mux_device.serial)
        afc = AfcService(lockdown)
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
    lockdown = await create_using_usbmux()
    afc = AfcService(lockdown)
    return await afc.get_file_contents(remote_path)


async def pull_and_open(remote_path: str, local_dir: str, expected_size):
    """Download to an ephemeral session-only folder (deleted when the app closes),
    then hand it to the OS default viewer - external apps need a real file path."""
    local_path = os.path.join(local_dir, os.path.basename(remote_path))
    if not (os.path.exists(local_path) and os.path.getsize(local_path) == expected_size):
        lockdown = await create_using_usbmux()
        afc = AfcService(lockdown)
        await afc.pull(remote_path, local_path, progress_bar=False)
    open_file_external(local_path)


async def pull_bulk(items, dest_dir: str):
    """Explicit bulk transfer: a real, permanent copy (unlike the ephemeral single-open
    cache) since the user asked for these files to land on their machine."""
    os.makedirs(dest_dir, exist_ok=True)
    lockdown = await create_using_usbmux()
    afc = AfcService(lockdown)
    for done, (remote_path, size) in enumerate(items, start=1):
        local_path = os.path.join(dest_dir, os.path.basename(remote_path))
        if not (os.path.exists(local_path) and os.path.getsize(local_path) == size):
            await afc.pull(remote_path, local_path, progress_bar=False)
        ui_queue.put(('transfer_progress', (done, len(items))))
    return dest_dir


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
        self.open_tempdir = tempfile.TemporaryDirectory(prefix='iphone_viewer_')

        root.title('iPhone Recent Files')
        root.geometry('980x460')
        root.protocol('WM_DELETE_WINDOW', self.on_close)

        top = ttk.Frame(root, padding=6)
        top.pack(fill=tk.X)
        self.status_var = tk.StringVar(value='Waiting for device...')
        ttk.Label(top, textvariable=self.status_var).pack(side=tk.LEFT)
        ttk.Button(top, text='Rescan', command=self.rescan).pack(side=tk.RIGHT)
        ttk.Button(top, text='Load older', command=self.load_older).pack(side=tk.RIGHT, padx=4)
        ttk.Button(top, text='Transfer selected', command=self.transfer_selected).pack(side=tk.RIGHT, padx=4)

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
                 f'permanently to {TRANSFER_DEST_DIR}.',
            padding=(6, 0), wraplength=960,
        ).pack(anchor=tk.W)

        self.root.after(150, self.drain_queue)

    def on_close(self):
        self.open_tempdir.cleanup()
        self.root.destroy()

    def rescan(self):
        self.status_var.set('Rescanning...')
        asyncio.run_coroutine_threadsafe(self._rescan_current(), self.loop)

    async def _rescan_current(self):
        try:
            lockdown = await create_using_usbmux()
            afc = AfcService(lockdown)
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
            size = (self.row_to_size.get(item) or 0) / 1_000_000
            mtime = self.row_to_mtime.get(item)
            self.show_text_preview(
                f'{icon_for(remote_path)}\n{name}\n{mtime}\n{size:.1f} MB\n\n'
                f'(video - double-click to open, no frame preview)'
            )
        else:
            self.show_text_preview(name)

    def _on_preview_bytes(self, req_id, fut):
        if req_id != self.preview_request_id:
            return  # selection moved on before this arrived; discard
        try:
            data = fut.result()
        except Exception as e:
            self.root.after(0, lambda: self.show_text_preview(f'Preview failed:\n{e}'))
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

    def transfer_selected(self):
        sel = self.tree.selection()
        if not sel:
            self.status_var.set('No files selected - ctrl/shift-click rows first.')
            return
        items = [(self.row_to_remote[i], self.row_to_size[i]) for i in sel if i in self.row_to_remote]
        self.status_var.set(f'Transferring 0/{len(items)}...')
        fut = asyncio.run_coroutine_threadsafe(pull_bulk(items, TRANSFER_DEST_DIR), self.loop)
        fut.add_done_callback(lambda f: ui_queue.put(('transfer_complete', f)))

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
                    done, total = payload
                    self.status_var.set(f'Transferring {done}/{total}...')
                elif kind == 'transfer_complete':
                    fut = payload
                    try:
                        dest = fut.result()
                        self.status_var.set(f'Transferred to {dest}')
                        open_file_external(dest)
                    except Exception as e:
                        self.status_var.set(f'Transfer failed: {e}')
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
