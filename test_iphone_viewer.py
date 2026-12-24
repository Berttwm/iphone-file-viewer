"""Unit test for pure logic + a device-gated integration smoke test.

Run:  python test_iphone_viewer.py
The integration test auto-skips if no Apple device is attached over USB.
"""
import asyncio
import gc
import io
import os
import queue
import tempfile
import threading
import time
import tkinter as tk
import unittest
import unittest.mock
import weakref
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import iphone_viewer
from iphone_viewer import (
    fetch_preview_bytes,
    fetch_video_preview,
    icon_for,
    local_name_for,
    pull_bulk,
    scan_recent,
)
from PIL import Image
from pymobiledevice3.services.afc import MAXIMUM_READ_SIZE
from pymobiledevice3.usbmux import list_devices


class IconForTest(unittest.TestCase):
    def test_video_extensions(self):
        self.assertEqual(icon_for('IMG_0001.MOV'), '\U0001F3A5')
        self.assertEqual(icon_for('clip.mp4'), '\U0001F3A5')

    def test_image_extensions(self):
        self.assertEqual(icon_for('IMG_0001.HEIC'), '\U0001F4F7')
        self.assertEqual(icon_for('photo.jpg'), '\U0001F4F7')

    def test_unknown_extension(self):
        self.assertEqual(icon_for('notes.txt'), '\U0001F4C4')


class LocalNameForTest(unittest.TestCase):
    def test_same_basename_different_folders_gets_different_names(self):
        a = local_name_for('/DCIM/149APPLE/IMG_0001.HEIC')
        b = local_name_for('/DCIM/150APPLE/IMG_0001.HEIC')
        self.assertNotEqual(a, b)

    def test_same_remote_path_is_idempotent(self):
        # required for the "already downloaded, skip re-pull" check to work correctly
        self.assertEqual(local_name_for('/DCIM/150APPLE/IMG_0001.HEIC'),
                          local_name_for('/DCIM/150APPLE/IMG_0001.HEIC'))


class AppTransferSelectionTest(unittest.TestCase):
    """Real seam: Tk Treeview selection -> App.transfer_selected() -> pull_bulk's
    arguments. No device needed - pull_bulk and fetch_preview_bytes are replaced
    with fakes so this stays fast and hermetic; it's testing the UI wiring (does a
    multi-row selection actually reach pull_bulk with every selected file?), not
    AFC itself, which is already covered elsewhere against a real device.

    This exists because a screenshot showed 3 rows highlighted in the Treeview but
    a transfer that only processed 1 file - tk's selection_add (what ctrl-click
    calls internally) was verified separately to work correctly, so this test
    covers the other half: that App actually reads the full selection when asked.
    """

    def test_transfer_selected_includes_every_ctrl_clicked_row(self):
        captured = {}

        async def fake_pull_bulk(items, dest_dir, cancel_event):
            captured['items'] = items
            return {'dest_dir': dest_dir, 'completed': [p for p, _ in items],
                     'cancelled': False, 'interrupted_file': None}

        async def fake_fetch_preview_bytes(remote_path):
            raise RuntimeError('no real preview in this test')

        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        app = None
        try:
            with unittest.mock.patch.object(iphone_viewer, 'pull_bulk', fake_pull_bulk), \
                 unittest.mock.patch.object(iphone_viewer, 'fetch_preview_bytes', fake_fetch_preview_bytes):
                root = tk.Tk()
                root.withdraw()
                app = iphone_viewer.App(root, loop)
                files = [
                    ('/DCIM/150APPLE/IMG_0001.JPG', datetime.now(), 1000),
                    ('/DCIM/150APPLE/IMG_0002.JPG', datetime.now(), 2000),
                    ('/DCIM/150APPLE/IMG_0003.JPG', datetime.now(), 3000),
                ]
                app.populate(files)
                row_ids = list(app.tree.get_children())

                # simulates ctrl-click: row 0, then row 2, deliberately skipping row 1
                app.tree.selection_set(row_ids[0])
                app.tree.selection_add(row_ids[2])
                app.on_select(None)
                self.assertEqual(app.transfer_btn.cget('text'), 'Transfer 2 files')
                self.assertEqual(str(app.open_btn.cget('state')), tk.DISABLED)
                app.transfer_selected()

                deadline = time.monotonic() + 2
                while 'items' not in captured and time.monotonic() < deadline:
                    time.sleep(0.01)
        finally:
            if app is not None:
                app.on_close()
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=2)

        self.assertIn('items', captured, 'pull_bulk was never called')
        selected_paths = {p for p, _ in captured['items']}
        self.assertEqual(selected_paths, {'/DCIM/150APPLE/IMG_0001.JPG', '/DCIM/150APPLE/IMG_0003.JPG'})

    def test_pending_transfer_is_kept_alive_until_completion(self):
        started = threading.Event()
        collected = threading.Event()
        finished = threading.Event()
        waiters = []

        async def stalled_pull(items, dest_dir, cancel_event):
            # No external object owns this waiter, as when a USB request is abandoned.
            waiter = asyncio.get_running_loop().create_future()
            waiters.append(weakref.ref(waiter))
            started.set()
            await waiter
            finished.set()
            return {'dest_dir': dest_dir, 'completed': [], 'cancelled': False, 'interrupted_file': None}

        def collect():
            gc.collect()
            collected.set()

        loop = asyncio.new_event_loop()
        loop.set_exception_handler(lambda _loop, _context: None)
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        root = tk.Tk()
        root.withdraw()
        app = iphone_viewer.App(root, loop)
        try:
            with unittest.mock.patch.object(iphone_viewer, 'pull_bulk', stalled_pull), \
                 unittest.mock.patch.object(iphone_viewer, 'ui_queue', queue.Queue()):
                app.populate([('/DCIM/100APPLE/IMG_0001.JPG', datetime.now(), 1000)])
                app.tree.selection_set(app.tree.get_children()[0])
                app.transfer_selected()
                self.assertTrue(started.wait(2))
                loop.call_soon_threadsafe(collect)
                self.assertTrue(collected.wait(2))
                waiter = waiters[0]()
                self.assertIsNotNone(waiter, 'the app discarded its active transfer')
                loop.call_soon_threadsafe(waiter.set_result, None)
                self.assertTrue(finished.wait(2))
        finally:
            app.on_close()
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=2)
            loop.close()

    def test_transfer_selected_refuses_to_start_a_second_overlapping_transfer(self):
        """The bug a stray click could otherwise cause: starting a second transfer
        while one is running would silently orphan the first one's cancel_event."""
        calls = []
        release = asyncio.Event()

        async def slow_pull_bulk(items, dest_dir, cancel_event):
            calls.append(items)
            await release.wait()
            return {'dest_dir': dest_dir, 'completed': [], 'cancelled': False, 'interrupted_file': None}

        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        app = None
        try:
            with unittest.mock.patch.object(iphone_viewer, 'pull_bulk', slow_pull_bulk):
                root = tk.Tk()
                root.withdraw()
                app = iphone_viewer.App(root, loop)
                app.populate([('/DCIM/150APPLE/IMG_0001.JPG', datetime.now(), 1000)])
                row_id = app.tree.get_children()[0]
                app.tree.selection_set(row_id)

                app.transfer_selected()  # starts the slow transfer
                time.sleep(0.05)         # let the coroutine actually begin
                app.transfer_selected()  # must be refused, not start a second one
                time.sleep(0.05)

                self.assertEqual(len(calls), 1, 'a second transfer must not have started')
        finally:
            loop.call_soon_threadsafe(release.set)
            if app is not None:
                app.on_close()
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=2)


class AppPreviewSelectionTest(unittest.TestCase):
    def test_video_duration_label_uses_whole_seconds(self):
        self.assertEqual(iphone_viewer.video_duration_label(20.173), '0:20')
        self.assertEqual(iphone_viewer.video_duration_label(3723.21), '1:02:03')
        self.assertEqual(iphone_viewer.video_duration_label(None), '')

    def test_large_video_selection_cancels_stale_work_and_reuses_the_frame(self):
        first = '/DCIM/100APPLE/IMG_0100.MOV'
        last = '/DCIM/100APPLE/IMG_0101.MP4'
        calls = []
        cancelled = threading.Event()

        async def preview(path, size):
            calls.append((path, size))
            if path == first:
                try:
                    await asyncio.get_running_loop().create_future()
                finally:
                    cancelled.set()
            return iphone_viewer.VideoCover(Image.new('RGB', (36, 24)), 2915.463)

        def wait_for(check):
            deadline = time.monotonic() + 2
            while not check() and time.monotonic() < deadline:
                root.update()
                time.sleep(0.01)
            self.assertTrue(check())

        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        root = tk.Tk()
        root.withdraw()
        app = iphone_viewer.App(root, loop)
        try:
            with unittest.mock.patch.object(iphone_viewer, 'fetch_video_preview', preview), \
                 unittest.mock.patch.object(iphone_viewer, 'ui_queue', queue.Queue()):
                app.populate([(first, datetime.now(), 6_000_000_000), (last, datetime.now(), 9_000_000_000)])
                first_row, last_row = app.tree.get_children()
                app.tree.selection_set(first_row)
                app.on_select(None)
                app.tree.selection_add(last_row)
                app.tree.focus(last_row)
                app.on_select(None)
                self.assertFalse(app.play_button.place_info())
                wait_for(lambda: app.current_preview_image is not None)
                self.assertEqual(calls, [(last, 9_000_000_000)])
                self.assertEqual(set(app.tree.selection()), {first_row, last_row})
                self.assertEqual(app.play_button.cget('text'), 'Play preview 48:35')
                self.assertTrue(app.play_button.cget('image'))
                self.assertEqual(float(app.play_button.place_info()['relx']), 0.5)
                self.assertEqual(float(app.play_button.place_info()['rely']), 0.5)
                self.assertEqual(str(app.play_button['state']), 'normal')
                self.assertEqual(app.play_button['cursor'], 'hand2')
                normal_image = app.play_image
                app.highlight_play_button(True)
                normal_pixel = root.tk.call(str(normal_image), 'get', 22, 5)
                self.assertNotEqual(root.tk.call(str(app.play_image), 'get', 22, 5), normal_pixel)
                app.highlight_play_button(False)
                self.assertEqual(root.tk.call(str(app.play_image), 'get', 22, 5), normal_pixel)

                app.tree.selection_set(first_row)
                app.on_select(None)
                wait_for(lambda: len(calls) == 2)
                app.tree.selection_set(last_row)
                app.on_select(None)
                self.assertIsNotNone(app.current_preview_image)
                wait_for(cancelled.is_set)
                self.assertEqual(calls, [(last, 9_000_000_000), (first, 6_000_000_000)])
        finally:
            app.on_close()
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=2)
            loop.close()


class AppFileListTest(unittest.TestCase):
    def test_earlier_files_add_to_the_list_without_discarding_selection(self):
        newest = '/DCIM/102APPLE/newest.AAE'
        earlier = '/DCIM/100APPLE/earlier.AAE'
        calls = []
        loop = asyncio.new_event_loop()
        thread = threading.Thread(target=loop.run_forever, daemon=True)
        thread.start()
        root = tk.Tk()
        root.withdraw()
        app = iphone_viewer.App(root, loop)

        async def scan(serial, count, before):
            calls.append((serial, count, before))
            return iphone_viewer.FilePage([(earlier, datetime(2026, 12, 1), 20)], ['100APPLE'], False)

        try:
            with unittest.mock.patch.object(app, 'scan_files', scan), \
                 unittest.mock.patch.object(iphone_viewer, 'ui_queue', queue.Queue()):
                app.change_phone('test-phone')
                app.show_file_page(iphone_viewer.FilePage(
                    [(newest, datetime(2026, 12, 24), 20)], ['102APPLE', '101APPLE'], True,
                ))
                (selected,) = app.tree.get_children()
                app.tree.selection_set(selected)
                app.on_select(None)
                app.earlier_btn.invoke()
                self.assertEqual(str(app.earlier_btn.cget('state')), tk.DISABLED)
                app.earlier_btn.invoke()
                deadline = time.monotonic() + 2
                while app.scan_future is not None and time.monotonic() < deadline:
                    root.update()
                    time.sleep(0.01)
                self.assertEqual(calls, [('test-phone', 2, '101APPLE')])
                self.assertEqual([app.row_to_remote[row] for row in app.tree.get_children()], [newest, earlier])
                self.assertEqual(app.tree.selection(), (selected,))
                self.assertEqual(str(app.open_btn.cget('state')), tk.NORMAL)
                self.assertEqual(str(app.earlier_btn.cget('state')), tk.DISABLED)
                self.assertIn('All 2 files shown', app.status_var.get())
        finally:
            app.on_close()
            loop.call_soon_threadsafe(loop.stop)
            thread.join(timeout=2)
            loop.close()


def _device_attached() -> bool:
    return len(asyncio.run(list_devices())) > 0


class TransferRecoveryTest(unittest.IsolatedAsyncioTestCase):
    async def test_missing_chunk_response_reconnects_and_resumes(self):
        prefix = b'a' * MAXIMUM_READ_SIZE
        tail = b'end'
        remote = '/DCIM/100APPLE/IMG_0001.MOV'
        size = len(prefix) + len(tail)
        phone = SimpleNamespace(identifier='test-phone')
        serials = []

        async def first_read(*_):
            if first.fread.await_count == 1:
                return prefix
            return await asyncio.get_running_loop().create_future()

        first = unittest.mock.AsyncMock()
        first.fread.side_effect = first_read
        second = unittest.mock.AsyncMock()
        second.fread.return_value = tail
        for afc in (first, second):
            afc.fopen.return_value = 1
            afc.stat.return_value = {'st_size': size, 'st_mtime': datetime(2026, 1, 1)}

        @asynccontextmanager
        async def sessions(serial=None):
            serials.append(serial)
            yield phone, first if len(serials) == 1 else second

        with tempfile.TemporaryDirectory() as dest_dir, \
             unittest.mock.patch.object(iphone_viewer, 'afc_session', sessions), \
             unittest.mock.patch.object(iphone_viewer, 'ui_queue', queue.Queue()), \
             unittest.mock.patch.object(iphone_viewer, 'TRANSFER_IO_TIMEOUT', 0.05, create=True):
            result = await asyncio.wait_for(pull_bulk([(remote, size)], dest_dir, threading.Event()), 2)
            dest = Path(dest_dir) / local_name_for(remote)
            self.assertEqual(dest.read_bytes(), prefix + tail)
            self.assertEqual(list(dest.parent.iterdir()), [dest])

        self.assertEqual(result['completed'], [remote])
        self.assertEqual(serials, [None, 'test-phone'])
        first.fclose.assert_not_awaited()
        second.fseek.assert_awaited_once_with(1, len(prefix))


@unittest.skipUnless(_device_attached(), 'no Apple device attached over USB')
class AfcIntegrationTest(unittest.TestCase):
    """Exercises the real seam: AFC over usbmux against whatever iPhone is plugged in."""

    def test_scan_recent_returns_sorted_stat_tuples(self):
        async def run():
            async with iphone_viewer.afc_session() as (_, afc):
                return await scan_recent(afc, folder_count=1)

        files = asyncio.run(run())
        self.assertGreater(len(files), 0, 'expected at least one file in the newest DCIM folder')
        mtimes = [mtime for _, mtime, _ in files]
        self.assertEqual(mtimes, sorted(mtimes, reverse=True), 'results must be newest-first')

    def test_fetch_preview_bytes_matches_stat_size(self):
        async def run():
            async with iphone_viewer.afc_session() as (_, afc):
                files = await scan_recent(afc, folder_count=1)
            path, _, size = next(f for f in files if f[0].lower().endswith(('.jpg', '.png', '.heic')))
            data = await fetch_preview_bytes(path)
            return data, size

        data, expected_size = asyncio.run(run())
        self.assertEqual(len(data), expected_size)
        self.assertTrue(io.BytesIO(data).read(4), 'fetched bytes should be non-empty and readable')

    def test_video_preview_reads_a_cover_without_a_subprocess_or_full_video_copy(self):
        async def run():
            async with iphone_viewer.afc_session() as (_, afc):
                files = await scan_recent(afc, folder_count=2)
            videos = [(p, s) for p, _, s in files
                      if p.lower().endswith(tuple(iphone_viewer.VIDEO_EXT)) and s]
            if not videos:
                return None
            remote_path, size = max(videos, key=lambda v: v[1])
            return await asyncio.wait_for(fetch_video_preview(remote_path, size), iphone_viewer.PREVIEW_TIMEOUT)

        with unittest.mock.patch.object(asyncio, 'create_subprocess_exec', side_effect=AssertionError), \
             unittest.mock.patch.object(iphone_viewer.AfcService, 'pull', side_effect=AssertionError):
            cover = asyncio.run(run())
        if cover is None:
            self.skipTest('no video in the newest 2 folders')
        self.assertGreater(min(cover.image.size), 0)
        self.assertLessEqual(max(cover.image.size), iphone_viewer.PREVIEW_MAX_PX)

    def test_pull_bulk_transfers_all_selected_files(self):
        async def run(dest_dir):
            async with iphone_viewer.afc_session() as (_, afc):
                files = await scan_recent(afc, folder_count=1)
            images = [(p, s) for p, _, s in files if p.lower().endswith(('.jpg', '.png', '.heic'))][:2]
            return images, await pull_bulk(images, dest_dir, threading.Event())

        with tempfile.TemporaryDirectory() as dest_dir:
            images, result = asyncio.run(run(dest_dir))
            self.assertEqual(result['dest_dir'], dest_dir)
            self.assertFalse(result['cancelled'])
            self.assertEqual(len(result['completed']), len(images))
            for remote_path, size in images:
                local_path = os.path.join(dest_dir, iphone_viewer.local_name_for(remote_path))
                self.assertTrue(os.path.exists(local_path))
                self.assertEqual(os.path.getsize(local_path), size)
            self.assertFalse(any(n.endswith('.partial') for n in os.listdir(dest_dir)),
                              'no .partial files should survive a clean completed transfer')

    def test_pull_bulk_processes_smallest_first(self):
        """Feeds pull_bulk items in reverse-size order and checks it still completes
        them smallest-first - quick wins land immediately, slow/large files last."""
        async def run(dest_dir):
            async with iphone_viewer.afc_session() as (_, afc):
                files = await scan_recent(afc, folder_count=1)
            images = [(p, s) for p, _, s in files if p.lower().endswith(('.jpg', '.png', '.heic')) and s][:4]
            if len(set(s for _, s in images)) < 2:
                return None
            images_desc = sorted(images, key=lambda it: it[1], reverse=True)
            return images_desc, await pull_bulk(images_desc, dest_dir, threading.Event())

        with tempfile.TemporaryDirectory() as dest_dir:
            outcome = asyncio.run(run(dest_dir))
            if outcome is None:
                self.skipTest('need at least 2 distinctly-sized images in the newest DCIM folder')
            images_desc, result = outcome
            size_by_path = dict(images_desc)
            expected_order = sorted((p for p, _ in images_desc), key=lambda p: size_by_path[p])
            self.assertEqual(result['completed'], expected_order)

    def test_cancel_before_start_transfers_nothing(self):
        async def run(dest_dir):
            async with iphone_viewer.afc_session() as (_, afc):
                files = await scan_recent(afc, folder_count=1)
            images = [(p, s) for p, _, s in files if p.lower().endswith(('.jpg', '.png', '.heic'))][:2]
            cancel_event = threading.Event()
            cancel_event.set()  # already cancelled before pull_bulk even starts
            return await pull_bulk(images, dest_dir, cancel_event)

        with tempfile.TemporaryDirectory() as dest_dir:
            result = asyncio.run(run(dest_dir))
            self.assertTrue(result['cancelled'])
            self.assertEqual(result['completed'], [])
            self.assertEqual(os.listdir(dest_dir), [])

    def test_cancel_after_first_file_keeps_it_and_skips_the_rest(self):
        """Cancel on the final progress update of the first, single-chunk file.

        Its complete bytes must land atomically even if Cancel arrives before
        the remote handle closes. The next file must never be finalized.
        """
        async def run(dest_dir):
            async with iphone_viewer.afc_session() as (_, afc):
                files = await scan_recent(afc, folder_count=1)
            small = next(((p, s) for p, _, s in files
                          if p.lower().endswith(('.jpg', '.png', '.heic')) and s and s <= MAXIMUM_READ_SIZE), None)
            large = next(((p, s) for p, _, s in files if s and s > 20_000_000), None)
            if small is None or large is None:
                return None, None
            items = [small, large]

            while not iphone_viewer.ui_queue.empty():
                iphone_viewer.ui_queue.get_nowait()

            cancel_event = threading.Event()
            task = asyncio.create_task(pull_bulk(items, dest_dir, cancel_event))
            while True:
                try:
                    kind, payload = iphone_viewer.ui_queue.get_nowait()
                except queue.Empty:
                    await asyncio.sleep(0.005)
                    continue
                if kind == 'transfer_progress' and payload[0] == 1:
                    cancel_event.set()  # file 1 is already fully written
                    break
            return await task, items

        with tempfile.TemporaryDirectory() as dest_dir:
            result, images = asyncio.run(run(dest_dir))
            if result is None:
                self.skipTest('need one image <=4MB and one file >20MB in the newest DCIM folder')
            self.assertTrue(result['cancelled'])
            self.assertEqual(result['completed'], [images[0][0]])
            first_local = os.path.join(dest_dir, iphone_viewer.local_name_for(images[0][0]))
            second_local = os.path.join(dest_dir, iphone_viewer.local_name_for(images[1][0]))
            self.assertTrue(os.path.exists(first_local))
            self.assertEqual(os.path.getsize(first_local), images[0][1])
            self.assertFalse(os.path.exists(second_local), 'second file must never have completed')
            self.assertFalse(any(n.endswith('.partial') for n in os.listdir(dest_dir)),
                              'a cancelled-before-start file must leave no .partial either')

    def test_same_basename_in_different_folders_does_not_collide(self):
        """Real seam: DCIM/xxxAPPLE folders reset their IMG_#### counter, so two distinct
        photos in different folders commonly share a basename. Without folder-prefixing,
        the second pull would silently overwrite (or false-skip, if sizes coincide) the
        first - this proves both land as distinct files with their own correct bytes."""
        async def run(dest_dir):
            async with iphone_viewer.afc_session() as (_, afc):
                files = await scan_recent(afc, folder_count=3)
            by_basename = {}
            for path, _, size in files:
                by_basename.setdefault(os.path.basename(path), []).append((path, size))
            collisions = [v for v in by_basename.values() if len(v) >= 2]
            if not collisions:
                return None
            pair = collisions[0][:2]
            result = await pull_bulk(list(pair), dest_dir, threading.Event())
            return pair, result

        with tempfile.TemporaryDirectory() as dest_dir:
            outcome = asyncio.run(run(dest_dir))
            if outcome is None:
                self.skipTest('no cross-folder basename collision in the newest 3 folders')
            pair, result = outcome
            self.assertEqual(len(result['completed']), 2)
            local_names = {iphone_viewer.local_name_for(p) for p, _ in pair}
            self.assertEqual(len(local_names), 2, 'folder-prefixed names must differ')
            for remote_path, size in pair:
                local_path = os.path.join(dest_dir, iphone_viewer.local_name_for(remote_path))
                self.assertTrue(os.path.exists(local_path))
                self.assertEqual(os.path.getsize(local_path), size)


if __name__ == '__main__':
    unittest.main()
