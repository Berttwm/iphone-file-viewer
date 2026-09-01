"""Unit test for pure logic + a device-gated integration smoke test.

Run:  python test_iphone_viewer.py
The integration test auto-skips if no Apple device is attached over USB.
"""
import asyncio
import io
import os
import tempfile
import unittest

from iphone_viewer import fetch_preview_bytes, icon_for, pull_bulk, scan_recent
from pymobiledevice3.lockdown import create_using_usbmux
from pymobiledevice3.services.afc import AfcService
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


def _device_attached() -> bool:
    return len(asyncio.run(list_devices())) > 0


@unittest.skipUnless(_device_attached(), 'no Apple device attached over USB')
class AfcIntegrationTest(unittest.TestCase):
    """Exercises the real seam: AFC over usbmux against whatever iPhone is plugged in."""

    def test_scan_recent_returns_sorted_stat_tuples(self):
        async def run():
            lockdown = await create_using_usbmux()
            afc = AfcService(lockdown)
            return await scan_recent(afc, folder_count=1)

        files = asyncio.run(run())
        self.assertGreater(len(files), 0, 'expected at least one file in the newest DCIM folder')
        mtimes = [mtime for _, mtime, _ in files]
        self.assertEqual(mtimes, sorted(mtimes, reverse=True), 'results must be newest-first')

    def test_fetch_preview_bytes_matches_stat_size(self):
        async def run():
            lockdown = await create_using_usbmux()
            afc = AfcService(lockdown)
            files = await scan_recent(afc, folder_count=1)
            path, _, size = next(f for f in files if f[0].lower().endswith(('.jpg', '.png', '.heic')))
            data = await fetch_preview_bytes(path)
            return data, size

        data, expected_size = asyncio.run(run())
        self.assertEqual(len(data), expected_size)
        self.assertTrue(io.BytesIO(data).read(4), 'fetched bytes should be non-empty and readable')

    def test_pull_bulk_transfers_all_selected_files(self):
        async def run(dest_dir):
            lockdown = await create_using_usbmux()
            afc = AfcService(lockdown)
            files = await scan_recent(afc, folder_count=1)
            images = [(p, s) for p, _, s in files if p.lower().endswith(('.jpg', '.png', '.heic'))][:2]
            return images, await pull_bulk(images, dest_dir)

        with tempfile.TemporaryDirectory() as dest_dir:
            images, returned_dir = asyncio.run(run(dest_dir))
            self.assertEqual(returned_dir, dest_dir)
            for remote_path, size in images:
                local_path = os.path.join(dest_dir, os.path.basename(remote_path))
                self.assertTrue(os.path.exists(local_path))
                self.assertEqual(os.path.getsize(local_path), size)


if __name__ == '__main__':
    unittest.main()
