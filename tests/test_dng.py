"""Small synthetic fixtures only. No private camera files are required."""
from datetime import datetime, timezone
from io import BytesIO
from types import SimpleNamespace
import time
import unittest

from PIL import Image, TiffImagePlugin

from app import dng, geo, meta
from app.images import read_limited, render, TooLarge
from app.storage import _is_media
from app.uploads import media_name
from test_offline import production_function


def mosaic():
    # Uncompressed Bayer data, rotated 90 degrees, without a JPEG preview.
    ifd = TiffImagePlugin.ImageFileDirectory_v2()
    for tag, value in {
        256: 320, 257: 240, 258: 16, 259: 1, 262: 32803, 273: 0,
        274: 6, 277: 1, 278: 240, 279: 320*240*2,
        33421: (2, 2), 33422: bytes([0, 1, 1, 2]),
        36867: "2022:02:11 01:25:42", 50706: bytes([1, 4, 0, 0]),
        50707: bytes([1, 1, 0, 0]), 50708: "Test camera", 50778: 21,
        50721: tuple(TiffImagePlugin.IFDRational(i % 4 == 0, 1) for i in range(9)),
    }.items():
        ifd[tag] = value
    file = BytesIO()
    ifd.save(file)
    file.write(b"\x00\x08" * (320*240))
    return file.getvalue()


class DngTests(unittest.TestCase):
    def test_extensions(self):
        for name in ("photo.DNG", "photo.dng"):
            self.assertTrue(_is_media(name))
            self.assertEqual(media_name(name), name)
        self.assertTrue(meta.needs_scan(".dng"))

    def test_phone_jpeg_in_dng(self):
        file = BytesIO()
        ex = Image.Exif()
        ex[50706] = bytes([1, 4, 0, 0])
        ex[36867] = "2022:02:11 01:25:42"
        Image.new("RGB", (320, 240)).save(file, format="JPEG", exif=ex)
        data = file.getvalue()
        self.assertIs(dng.preview(data, 240), data)
        self.check_time(data)

    def check_time(self, data):
        captured = meta.taken_at(BytesIO(data), ".dng", len(data), timezone.utc)
        self.assertEqual(captured, datetime(2022, 2, 11, 1, 25, 42, tzinfo=timezone.utc).timestamp())

    def test_mosaic_and_viewer(self):
        data = mosaic()
        self.check_time(data)
        info = geo.exif_info(data)
        self.assertEqual((info["width"], info["height"]), (240, 320))
        cfg = SimpleNamespace(max_decode_mb=20, thumb_size=400, image_format="webp", preview_size=2048)
        scope = dict(S=cfg, time=time, dng=dng, TooLarge=TooLarge, read_limited=read_limited,
                     storage=SimpleNamespace(open=lambda _: BytesIO(data)), render=render)
        p = SimpleNamespace(ext=".dng", video=False, rel="raw.dng")
        thumb = production_function("app/main.py", "_produce", globals_=scope)(p, 120, 75)
        quick, full = production_function("app/main.py", "_produce_pair", globals_=scope)(p, 160, 75, {})
        for pixels, size in [(thumb, (90, 120)), (quick, (120, 160)), (full, (240, 320))]:
            with Image.open(BytesIO(pixels)) as image:
                image.load()
                self.assertEqual(image.size, size)

    def test_bad_header(self):
        with self.assertRaises(ValueError):
            dng.preview(b"not an image", 240)
