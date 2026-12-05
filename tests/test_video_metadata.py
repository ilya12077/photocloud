import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from app import video
from app.db import DB, INFO_EVERY, INFO_VERSION


class VideoMetadataTests(unittest.TestCase):
    def test_signed_iso6709_and_fallback_tags(self):
        for key in ("location", "location-eng", "com.apple.quicktime.location.ISO6709"):
            info = video.metadata_from_probe({"format": {"tags": {key: "-33.8650+151.2094+15.0/"}}})
            self.assertEqual(info, {"lat": -33.865, "lon": 151.2094})
        info = video.metadata_from_probe({"format": {"tags": {"location": "+12.3456+098.7654/"}}})
        self.assertEqual(info, {"lat": 12.3456, "lon": 98.7654})
        for raw in ("+91.0+037.0/", "+55.0-181.0/", "bad", "+00.0+000.0/"):
            self.assertEqual(video.metadata_from_probe({"format": {"tags": {"location": raw}}}), {})

    def test_probe_uses_bounded_subprocess(self):
        result = subprocess.CompletedProcess([], 0, b'{"streams":[]}', b"")
        with patch.object(video.shutil, "which", return_value="/synthetic/ffprobe"), \
             patch.object(video, "_run", return_value=result) as run:
            self.assertEqual(video.probe_metadata("http://127.0.0.1:1234/source", "http,tcp", ".mp4"), {})
            cmd, timeout = run.call_args.args
            self.assertEqual(timeout, 20)
            self.assertEqual(cmd[0], "/synthetic/ffprobe")
            self.assertEqual(run.call_args.kwargs,
                             {"max_stdout": 1024**2, "max_stderr": 512*1024, "child_limits": True})
            run.side_effect = subprocess.TimeoutExpired(cmd, 20)
            with self.assertRaises(TimeoutError):
                video.probe_metadata("http://127.0.0.1:1234/source", "http,tcp", ".mp4")

    @unittest.skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "system ffmpeg/ffprobe")
    def test_real_mp4_range_source(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "sample.mp4"
            subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i",
                            "color=c=black:s=64x48:r=1", "-t", "1",
                            "-c:v", "mpeg4", "-metadata", "location=+12.3456+098.7654/",
                            str(path)], check=True, timeout=20)
            with path.open("rb") as source:
                info = video.local_video_info(source, ".mp4")
            self.assertEqual((info["lat"], info["lon"]), (12.3456, 98.7654))
            self.assertEqual((info["width"], info["height"]), (64, 48))


class MetadataRefreshTests(unittest.TestCase):
    def test_v6_migration_preserves_cached_photo_details_and_capture_dates(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "photocloud.db"
            db = DB(path)
            cases = [("still", "flower.jpg"), ("motion", "flower.MOV")]
            for ident, name in cases:
                db.run("INSERT INTO upload_catalogue VALUES(?,?,?,?,?)",
                       (ident, "sha", json.dumps({"name": name}), 123.0, '{"width":640}'))
                db.run("INSERT INTO upload_imports VALUES(?,?,?,?,?,?)",
                       (ident, "sha", "folder/" + name, 5, 6, 7))
                db.run("INSERT INTO upload_import_details VALUES(?,?,?,?)",
                       (ident, "sha", 123.0, '{"width":640}'))
            db.run("PRAGMA user_version=5")
            db.con.close()
            db = DB(path)
            self.addCleanup(db.con.close)
            for table in ("upload_catalogue", "upload_import_details"):
                self.assertEqual(db.run(f"SELECT id,taken,info FROM {table} ORDER BY id"),
                                 [("motion", 123.0, None), ("still", 123.0, '{"width":640}')])


    def test_empty_result_is_current_until_due_and_version_changes(self):
        with tempfile.TemporaryDirectory() as root:
            db = DB(Path(root) / "data.sqlite")
            try:
                with patch("app.db.time.time", return_value=10000000):
                    db.info_put("video", "{}")
                    self.assertIn("video", db.info_current_keys())
                with patch("app.db.time.time", return_value=10000000 + INFO_EVERY):
                    self.assertNotIn("video", db.info_current_keys())
                    self.assertEqual(db.info_get("video"), "{}")
                    db.info_put_many([("video", '{"lat":1,"lon":2}')])
                    self.assertIn("video", db.info_current_keys())
                    with patch("app.db.INFO_VERSION", INFO_VERSION + 1):
                        self.assertNotIn("video", db.info_current_keys())
                        self.assertEqual(db.info_get("video"), '{"lat":1,"lon":2}')
            finally:
                db.con.close()
