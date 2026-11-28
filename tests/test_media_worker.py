import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from PIL import Image
from app import media_worker


@unittest.skipUnless(sys.platform.startswith("linux"), "Unix socket worker")
class IsolatedMediaTests(unittest.TestCase):
    def test_worker_reads_one_source_and_fails_closed(self):
        with tempfile.TemporaryDirectory() as root:
            socket_path = str(Path(root) / "media.sock")
            with patch.dict(os.environ, {"MEDIA_WORKER_SOCKET": socket_path}):
                child = subprocess.Popen([sys.executable, "-m", "app.media_worker"])
                try:
                    for _ in range(100):
                        if Path(socket_path).is_socket():
                            break
                        time.sleep(.05)
                    self.assertTrue(Path(socket_path).is_socket())
                    raw = io.BytesIO()
                    Image.new("RGB", (320, 160), "red").save(raw, "JPEG")
                    data = raw.getvalue()
                    result = media_worker.request("image", lambda: io.BytesIO(data),
                        ext=".jpg", box=80, quality=60, fmt="webp", limit=1024**2)
                    with Image.open(io.BytesIO(result)) as im:
                        self.assertEqual(im.size, (80, 40))
                    info = media_worker.request("info", lambda: io.BytesIO(data),
                        ext=".jpg", limit=1024**2)
                    self.assertEqual(info["width"], 320)
                    self.assertIsNone(media_worker.request("taken", lambda: io.BytesIO(data), ext=".jpg", tz="UTC"))
                    import datetime, struct
                    ts = 1700000000
                    seconds = int(ts - datetime.datetime(1904, 1, 1, tzinfo=datetime.timezone.utc).timestamp())
                    mvhd = struct.pack(">I4sII", 16, b"mvhd", 0, seconds)
                    raw = struct.pack(">I4s", 8+len(mvhd), b"moov") + mvhd
                    self.assertEqual(media_worker.request("taken", lambda: io.BytesIO(raw), ext=".mp4", tz="UTC"),ts)
                    with self.assertRaises(ValueError):
                        media_worker.request("shell", lambda: io.BytesIO(data))
                finally:
                    child.terminate()
                    child.wait(timeout=10)
                with self.assertRaises(OSError):
                    media_worker.request("image", lambda: io.BytesIO(data),
                        ext=".jpg", box=80, quality=60, fmt="webp", limit=1024**2)
