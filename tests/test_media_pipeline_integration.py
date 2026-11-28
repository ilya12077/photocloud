"""Integration tests for the real index, persistent caches and shared worker.

Only the clock, SMB boundary and notification/damage services are substituted.
The index, image decoder, database, hash worker and job queue are production code.
"""
import datetime
import hashlib
import logging
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from PIL import Image, UnidentifiedImageError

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
                     TooLarge=TooLarge, Image=Image,
                     _verify_checked=0, _verify_attempt=None, audit=Mock(),
                     _unhashed=lambda: any(not self.db.hash_get(p.cache_key())
                                           for p in self.library.by_id.values()))
        for name in ("_failure_due", "_thumbnail_retry_plan", "_pthumbs_run", "_auto_thumbs_tick",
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
            self.assertTrue(self.library.payload)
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
