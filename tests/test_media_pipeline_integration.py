"""Integration tests for the real index, persistent caches and shared worker.

Only the clock, SMB boundary and notification/damage services are substituted.
The index, image decoder, database, hash worker and job queue are production code.
"""
import asyncio
import datetime
import hashlib
import logging
import os
import re
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from fastapi import HTTPException
from PIL import Image, UnidentifiedImageError

from app import video
from app.activity import ArchiveScanDebounce
from app.db import DB, ThumbStore
from app.images import render, TooLarge
from app.library import Library
from app.processing import ProcessingQueue
from app.storage import LocalStorage, is_connection_error, is_missing
from test_offline import production_function


class MediaPipelineIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.archive = self.root / "archive"
        self.archive.mkdir()
        self.storage = LocalStorage(str(self.archive))
        self.db = DB(self.root / "server.sqlite")
        self.addCleanup(self.db.con.close)
        self.thumbs = ThumbStore(self.root / "thumbs.sqlite")
        self.addCleanup(self.thumbs.con.close)
        self.queue = ProcessingQueue()
        self.library = Library(datetime.timezone.utc, meta_threads=1, db=self.db)
        self.library.background_submit = self.queue.submit
        self.library.thumbstore = self.thumbs
        self.library.hash_wanted = lambda: True
        self.library.hash_reader = lambda p, stop: hashlib.sha256(self.storage.local_path(p.rel).read_bytes()).hexdigest()
        self.library.info_reader = self.read_info
        self.library.snapshot = self.root / "index.json.gz"
        self.pc = SimpleNamespace(up=True)
        self.clock = SimpleNamespace(offset=0)
        self.time = SimpleNamespace(time=lambda: time.time() + self.clock.offset, monotonic=time.monotonic)
        self.job = SimpleNamespace(thread=None, stop=threading.Event(), state="")
        self.pass_state = {}
        self.reads = []
        self.offline = False
        self.kind = lambda k: "webp:32:72" if k == "s" else "webp:64:72"
        config = SimpleNamespace(index_ttl=600, thumb_size=64, thumb_small_size=32,
                                 thumb_quality=72, image_format="webp")
        scope = dict(library=self.library, db=self.db, pthumbs=self.thumbs, storage=self.storage,
                     processing=self.queue, PT=self.job,
                     VT=SimpleNamespace(thread=None, stop=threading.Event(), state=""), FFMPEG=False,
                     PC=self.pc, S=config, time=self.time, _thumb_pass=self.pass_state,
                     _pkind=self.kind, _produce=self.produce, render=render,
                     is_connection_error=is_connection_error, is_missing=is_missing,
                     log=logging.getLogger(__name__), tokens=SimpleNamespace(any=lambda: True),
                     _safe=lambda f: f(), _damaged_check=lambda: None,
                     _vthumbs_run=lambda: None, VERIFY_EVERY=90*86400,
                     thumb_cache={}, loop=SimpleNamespace(call_soon_threadsafe=lambda f: f()),
                     _upload_warm_seen=set(), UnidentifiedImageError=UnidentifiedImageError,
                     TooLarge=TooLarge, Image=Image, video=video,
                     _verify_checked=0, _verify_attempt=None, audit=Mock(),
                     _unhashed=lambda: any(not self.db.hash_get(p.cache_key())
                                           for p in self.library.by_id.values()))
        for name in ("_failure_due", "_thumbnail_retry_plan", "_thumbnail_error", "_pthumbs_run", "_auto_thumbs_tick",
                     "_validate_cached_image", "_audit_saved_thumbnails", "_cache_audit_tick",
                     "_background_index_tick", "_verify_tick"):
            fn = production_function("app/main.py", name, globals_=scope)
            scope[name] = fn
        # AST extraction creates a globals dict per function; the dependency
        # objects and shared signature dict are the same in all of them.
        self.tick = scope["_background_index_tick"]
        self.verify_tick = scope["_verify_tick"]
        self.addCleanup(self.drain)

    def read_info(self, p):
        with Image.open(self.storage.local_path(p.rel)) as image:
            return {"width": image.width, "height": image.height}

    def produce(self, p, box, quality, _):
        self.reads.append(p.rel)
        if self.offline:
            raise ConnectionError("SMB disconnected")
        return render(self.storage.local_path(p.rel).read_bytes(), box, quality, "webp")

    def photo(self, name):
        Image.new("RGB", (80, 60), "red").save(self.archive / name)

    def index(self):
        self.assertTrue(self.library.start_build(self.storage))
        self.library._thread.join(5)
        self.assertFalse(self.library._thread.is_alive())
        self.assertEqual(self.library.state, "ready")

    def drain(self):
        # A sentinel follows all submitted jobs in the real FIFO worker.
        self.assertTrue(self.queue.submit("test-drain", lambda: None).finished.wait(10))

    def key(self, name):
        return next(p.cache_key() for p in self.library.by_id.values() if p.rel == name)

    def test_empty_database_index_and_gallery_independent_of_background_queue(self):
        self.photo("one.jpg")
        entered, release = threading.Event(), threading.Event()

        def blocked():
            entered.set()
            release.wait(10)

        blocker = self.queue.submit("test-block", blocked)
        try:
            self.assertTrue(entered.wait(2))
            self.index()
            self.tick()
            self.tick()
            waiting = self.queue.snapshot()["waiting"]
            self.assertEqual(len(waiting), len(set(waiting)))
            self.assertIn("hashes", waiting)
            self.assertIn("photo-thumbnails", waiting)
            self.assertIn("metadata", waiting)
            self.photo("two.jpg")
            self.index()
            self.assertEqual({p.rel for p in self.library.by_id.values()}, {"one.jpg", "two.jpg"})
            self.assertEqual(self.library.view(None).count, 2)
            self.assertTrue(blocker.is_alive())
        finally:
            release.set()
        self.drain()
        self.tick()
        self.drain()
        for name in ("one.jpg", "two.jpg"):
            key = self.key(name)
            self.assertEqual(self.db.hash_get(key), hashlib.sha256((self.archive/name).read_bytes()).hexdigest())
            self.assertIsNotNone(self.db.info_get(key))
            for variant in ("s", "t"):
                self.assertIsNotNone(self.thumbs.get(key, self.kind(variant)))
        reads = list(self.reads)
        self.tick()
        self.drain()
        self.assertEqual(self.reads, reads)

    def test_disconnected_worker_and_corrupt_file_retry_on_new_index(self):
        self.photo("valid.jpg")
        (self.archive / "broken.jpg").write_bytes(b"not an image")
        self.index()
        self.offline = True
        self.tick()
        self.drain()
        self.assertEqual(self.job.state, "pc")
        self.assertEqual(self.db.thumbnail_failures("photo", self.kind("s")+"|"+self.kind("t")), {})
        reads = list(self.reads)
        self.pc.up = False
        self.tick()
        self.drain()
        self.assertEqual(self.reads, reads)
        self.pc.up = True
        self.offline = False
        self.index()
        self.tick()
        self.drain()
        kind = self.kind("s")+"|"+self.kind("t")
        broken = self.key("broken.jpg")
        self.assertIn(broken, self.db.thumbnail_failures("photo", kind))
        report = self.db.thumbnail_diagnostics("photo")
        self.assertEqual(len(report), 1)
        self.assertTrue(report[0]["path"].endswith("broken.jpg"))
        self.assertIn("UnidentifiedImageError", report[0]["reason"])
        self.assertEqual(report[0]["attempts"], 1)
        self.assertIsNotNone(self.thumbs.get(self.key("valid.jpg"), self.kind("t")))
        reads = list(self.reads)
        for _ in range(3):
            self.tick()
            self.drain()
        self.assertEqual(self.reads, reads)
        self.clock.offset += 601
        self.index()
        self.tick()
        self.drain()
        self.assertEqual(self.reads.count("broken.jpg"), reads.count("broken.jpg")+1)
        self.assertEqual(self.reads.count("valid.jpg"), reads.count("valid.jpg"))

    def test_thumbnail_report_separates_audio_and_failed_video(self):
        key = "Архив/Звук.3gp\0" + "123\0" + "1700000000"
        self.db.vthumb_put(key, "audio", b"")
        self.db.vthumb_put("film.mp4", "webp", b"frame")
        broken = "Кино/Ошибка.mov\0" + "555\0" + "1700000000"
        self.db.thumbnail_failed("video", broken, "webp", 123, "ValueError")
        self.db.thumbnail_failed("video", broken, "webp", 456, "moov atom not found")
        self.db.thumbnail_failed("upload", "unrelated", "webp", 456, "decode")
        self.assertEqual([x["path"] for x in self.db.thumbnail_diagnostics("audio")], ["Архив/Звук.3gp"])
        item, = self.db.thumbnail_diagnostics("video")
        self.assertEqual((item["path"], item["size"], item["attempts"]), ("Кино/Ошибка.mov", 555, 2))
        self.assertEqual(item["reason"], "moov atom not found")
        self.db.thumbnail_recovered("video", broken, "webp")
        self.assertEqual(self.db.thumbnail_diagnostics("video"), [])

    def test_ffmpeg_diagnostic_redacts_internal_token(self):
        detail = video._clean_err(b"moov atom not found\nhttp://127.0.0.1/internal/raw/a?k=private_key-1: invalid data")
        self.assertNotIn("private_key", detail)
        self.assertIn("moov atom not found", detail)

    def test_due_audit_repairs_thumbnail_and_preserves_original_hash(self):
        self.photo("one.jpg")
        self.index()
        self.tick()
        self.drain()
        key = self.key("one.jpg")
        original = self.db.hash_get(key)
        good = self.thumbs.get(key, self.kind("t"))
        self.thumbs._q("UPDATE thumbs SET data=? WHERE key=? AND kind=?", (b"corrupt", key, self.kind("t")))
        self.db.kv_set("media_audit_last", time.time() - 90*86400 - 1)
        self.db.kv_set("verify_last", time.time() - 90*86400 - 1)
        self.tick()
        self.drain()
        self.verify_tick()
        self.drain()
        self.tick()
        self.drain()
        self.assertEqual(self.thumbs.get(key, self.kind("t")), good)
        self.assertEqual(self.db.hash_get(key), original)
        self.assertEqual(self.library.verify_state, "done")
        self.assertEqual(self.library.verify_bad, 0)
        self.assertGreater(float(self.db.kv_get("media_audit_last")), time.time()-60)


    def test_file_event_and_periodic_scan_drive_same_queue(self):
        self.db.run("CREATE TABLE archive_events(id TEXT PRIMARY KEY,at REAL,kind TEXT,src TEXT,dst TEXT,received REAL)")
        self.photo("old.jpg")
        self.index()
        self.tick()
        self.drain()
        gate = ArchiveScanDebounce(20, 180)

        async def thread(fn, *args):
            return fn(*args)

        event_endpoint = production_function("app/main.py", "pc_changes", globals_=dict(
            app=SimpleNamespace(post=lambda _: lambda f: f), Depends=lambda _: None,
            require_pc=None, _pc_json=lambda r: r, time=time, re=re,
            db=self.db, run_in_threadpool=thread, archive_scan=gate,
            HTTPException=HTTPException, JSONResponse=dict, no_store=lambda x: x))
        self.pc.is_up = AsyncMock(side_effect=lambda: self.pc.up)
        self.pc.wake_at = 0
        self.pc.revived = False

        def watch_once():
            sleep = AsyncMock(side_effect=[None, asyncio.CancelledError()])
            watch = production_function("app/main.py", "_pc_watch", globals_=dict(
                asyncio=SimpleNamespace(sleep=sleep), PC=self.pc, library=self.library, processing=self.queue,
                storage=self.storage, db=self.db, archive_scan=gate,
                S=SimpleNamespace(index_ttl=600), run_in_threadpool=thread,
                _refresh_pending_catalogue=AsyncMock(return_value=[]),
                _queue_upload_previews=Mock(), _index_error=Mock(),
                _background_index_tick=self.tick, _backup_stale_check=lambda: None,
                _verify_tick=lambda: None, log=logging.getLogger(__name__)))
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(watch())
            if self.library._thread:
                self.library._thread.join(5)
                self.assertFalse(self.library._thread.is_alive())
            if not self.queue.uploading():
                self.drain()

        generation = self.library.built_at
        self.photo("event.jpg")
        event = ["a"*32, time.time(), "created", "event.jpg", ""]
        asyncio.run(event_endpoint({"events": [event]}))
        watch_once()
        self.assertEqual(self.library.built_at, generation, "debounce must defer the scan")
        gate.note(now=time.monotonic()-21)
        self.queue.upload_grace = 0
        self.queue.begin_foreground(upload=True)
        try:
            with patch.object(self.library, "start_build", wraps=self.library.start_build) as start:
                watch_once()
                start.assert_not_called()
        finally:
            self.queue.end_foreground(upload=True)
        watch_once()
        watch_once()  # after index publication, queue its heavy tasks
        self.assertEqual(self.library.view(None).count, 2)
        self.assertIsNotNone(self.thumbs.get(self.key("event.jpg"), self.kind("t")))

        generation = self.library.built_at
        self.photo("periodic.jpg")  # no event; discover using the 10-minute fallback
        self.library.attempted_at = time.time() - 599
        watch_once()
        self.assertEqual(self.library.built_at, generation)
        self.library.attempted_at = time.time() - 601
        watch_once()
        watch_once()
        self.assertEqual(self.library.view(None).count, 3)
        self.assertIsNotNone(self.db.hash_get(self.key("periodic.jpg")))
        self.assertIsNotNone(self.thumbs.get(self.key("periodic.jpg"), self.kind("s")))

    def test_quarterly_verification_reports_corruption_with_unchanged_stamp(self):
        self.photo("original.jpg")
        self.index()
        self.tick()
        self.drain()
        path = self.archive / "original.jpg"
        key = self.key("original.jpg")
        original = self.db.hash_get(key)
        stamp = path.stat()
        path.write_bytes(b"x" * stamp.st_size)
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.library.on_mismatch = Mock()
        self.db.kv_set("verify_last", time.time() - 90*86400 - 1)
        self.verify_tick()
        self.drain()
        self.assertEqual(self.library.verify_state, "done")
        self.assertEqual(self.library.verify_bad, 1)
        self.assertEqual(self.db.hash_get(key), original)
        photo, old, new = self.library.on_mismatch.call_args.args
        self.assertEqual(photo.rel, "original.jpg")
        self.assertEqual(old, original)
        self.assertEqual(new, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_offline_restart_can_read_last_index_and_cached_thumbnails(self):
        self.photo("one.jpg")
        self.index()
        self.tick()
        self.drain()
        self.pc.up = False
        reopened = DB(self.root / "server.sqlite")
        self.addCleanup(reopened.con.close)
        restarted = Library(datetime.timezone.utc, db=reopened)
        restarted.snapshot = self.library.snapshot
        self.assertTrue(restarted.load_snapshot())
        self.assertEqual(restarted.view(None).count, 1)
        photo = next(iter(restarted.by_id.values()))
        reopened_thumbs = ThumbStore(self.root / "thumbs.sqlite")
        self.addCleanup(reopened_thumbs.con.close)
        self.assertIsNotNone(reopened_thumbs.get(photo.cache_key(), self.kind("s")))
        self.assertIsNotNone(reopened.info_get(photo.cache_key()))


    def test_interrupted_quarterly_verify_resumes_only_unchecked_files(self):
        self.photo("one.jpg")
        self.photo("two.jpg")
        self.index()
        self.tick()
        self.drain()
        self.db.kv_set("verify_last", time.time() - 90*86400 - 1)
        reader = self.library.hash_reader
        reads = []
        disconnected = True

        def intermittent(p, stop):
            reads.append(p.rel)
            if p.rel == "two.jpg" and disconnected:
                raise ConnectionError("SMB disconnected during verification")
            return reader(p, stop)

        self.library.hash_reader = intermittent
        self.verify_tick()
        self.drain()
        self.assertEqual(self.library.verify_state, "error")
        since = self.db.kv_get("verify_since")
        self.assertIsNotNone(since)
        self.assertEqual(set(self.db.hashes_unchecked(float(since))), {self.key("two.jpg")})
        self.assertCountEqual(reads, ["one.jpg", "two.jpg"])

        self.clock.offset += 61
        self.verify_tick()
        self.drain()
        self.assertCountEqual(reads, ["one.jpg", "two.jpg"])
        disconnected = False
        self.index()
        self.clock.offset += 61
        self.verify_tick()
        self.drain()
        self.assertEqual(self.library.verify_state, "done")
        self.assertEqual(self.db.hashes_unchecked(float(since)), {})
        self.assertEqual(reads.count("one.jpg"), 1)
        self.assertEqual(reads.count("two.jpg"), 2)
        self.clock.offset += 61
        self.verify_tick()
        self.assertIsNone(self.db.kv_get("verify_since"))
        self.assertGreater(float(self.db.kv_get("verify_last")), float(since))
