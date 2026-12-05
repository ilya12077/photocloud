import logging
import tempfile
import time
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.db import DB
from app.processing import ProcessingQueue
from test_offline import production_function


class AutomaticThumbnailTests(unittest.TestCase):
    def test_no_new_thumbnails_logs_cached_counts_not_zero_progress(self):
        def photo(key, video=False):
            return SimpleNamespace(video=video, live=False, cache_key=lambda: key)
        library = SimpleNamespace(by_id={
            "p": photo("p"), "missing": photo("missing"),
            "v": photo("v", True), "audio": photo("audio", True),
        })
        def retry_plan(scope, kind, photos, have):
            return 1, {}, []
        logger = logging.getLogger("test.thumbnail.counts")
        pt, vt = SimpleNamespace(), SimpleNamespace()
        scope = dict(library=library, PT=pt, VT=vt, log=logger, time=time,
                     S=SimpleNamespace(image_format="webp", thumb_small_size=240, thumb_quality=72),
                     _pkind=lambda k: k,
                     pthumbs=SimpleNamespace(keys=lambda k: {"p"}, fresh=Mock()),
                     db=SimpleNamespace(vthumb_keys=lambda k: {"audio"} if k == "audio" else {"v"}),
                     _thumbnail_retry_plan=retry_plan)
        with self.assertLogs(logger, level="INFO") as messages:
            production_function("app/main.py", "_pthumbs_run", globals_=scope)()
            production_function("app/main.py", "_vthumbs_run", globals_=scope)()
        self.assertEqual(len(messages.output), 2)
        self.assertIn("сохранено для 1 из 2 фото, к обработке: 0, отложено: 1", messages.output[0])
        self.assertIn("сохранено для 1 из 2 видео, только звук: 1, к обработке: 0, отложено: 0", messages.output[1])
        self.assertEqual((pt.state, vt.state), ("done", "done"))

    def test_runs_once_per_index_unless_connection_failed(self):
        def job():
            return SimpleNamespace(thread=None,stop=Mock(),state="done")
        pt,vt=job(),job()
        library=SimpleNamespace(by_id={"a":object()},built_at=10,state="ready")
        pc=SimpleNamespace(up=True)
        threads=[]
        def submit(*args):
            t=Mock()
            t.is_alive.return_value=False
            threads.append(t)
            return t
        now=SimpleNamespace(value=1000)
        scope=dict(PC=pc,library=library,PT=pt,VT=vt,FFMPEG=True,
                   _pthumbs_run=Mock(),_vthumbs_run=Mock(),_pkind=lambda k:k,
                   _thumb_pass={},processing=SimpleNamespace(submit=submit),
                   time=SimpleNamespace(monotonic=lambda:now.value))
        tick=production_function("app/main.py","_auto_thumbs_tick",globals_=scope)
        tick()
        self.assertEqual(len(threads),2)
        now.value+=3600
        tick()
        self.assertEqual(len(threads),2)
        pt.state="pc"
        tick()
        self.assertEqual(len(threads),3)
        pc.up=False
        library.built_at=11
        tick()
        self.assertEqual(len(threads),3)
        pc.up=True
        pt.thread.is_alive.return_value=True
        tick()
        self.assertEqual(len(threads),4)
        pt.thread.is_alive.return_value=False
        tick()
        self.assertEqual(len(threads),5)

    def test_failure_survives_restart_and_retries_only_on_new_scan(self):
        due=production_function("app/main.py","_failure_due")
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/"db.sqlite"
            db=DB(path)
            with patch("app.db.time.time",return_value=1000):
                db.thumbnail_failed("photo","a","kind",100,"ValueError")
            db.con.close()
            db=DB(path)
            failure=db.thumbnail_failures("photo","kind")["a"]
            self.assertFalse(due(failure,100,9999,600))
            self.assertFalse(due(failure,101,1100,600))
            self.assertTrue(due(failure,102,1600,600))
            self.assertTrue(due(None,100,1001,600))
            db.thumbnail_recovered("photo","a","kind")
            self.assertEqual(db.thumbnail_failures("photo","kind"),{})
            db.con.close()

    def test_background_jobs_coalesce_and_never_overlap(self):
        q=ProcessingQueue()
        started,release=threading.Event(),threading.Event()
        order=[]
        def first():
            order.append("first")
            started.set()
            release.wait(5)
        def second():
            order.append("second")
        a=q.submit("photos",first)
        self.assertTrue(started.wait(2))
        b=q.submit("hashes",second)
        self.assertIs(a,q.submit("photos",lambda:order.append("duplicate")))
        self.assertTrue(b.is_alive())
        self.assertEqual(q.snapshot()["waiting"],["hashes"])
        release.set()
        self.assertTrue(b.finished.wait(5))
        self.assertEqual(order,["first","second"])

    def test_running_background_job_waits_for_all_foreground_requests(self):
        queue = ProcessingQueue()
        started, next_unit = threading.Event(), threading.Event()
        completed = []

        def job():
            started.set()
            next_unit.wait(2)
            completed.append(queue.checkpoint())

        pending = queue.submit("hashes", job)
        self.assertTrue(started.wait(2))
        queue.begin_foreground()
        queue.begin_foreground()
        try:
            next_unit.set()
            self.assertFalse(pending.finished.wait(0.15))
        finally:
            queue.end_foreground()
        try:
            self.assertFalse(pending.finished.wait(0.15))
            queued = queue.submit("thumbnails", lambda: completed.append(True))
            self.assertFalse(queued.finished.is_set())
        finally:
            queue.end_foreground()
        self.assertTrue(pending.finished.wait(2))
        self.assertTrue(queued.finished.wait(2))
        self.assertEqual(completed, [True, True])

    def test_paused_checkpoint_honours_stop(self):
        queue = ProcessingQueue()
        stop = threading.Event()
        waiting, done = threading.Event(), threading.Event()
        results = []

        def checkpoint():
            waiting.set()
            results.append(queue.checkpoint(stop))
            done.set()

        queue.begin_foreground()
        threading.Thread(target=checkpoint, daemon=True).start()
        try:
            self.assertTrue(waiting.wait(2))
            self.assertFalse(done.wait(0.15))
            stop.set()
            self.assertTrue(done.wait(2))
            self.assertEqual(results, [False])
        finally:
            queue.end_foreground()
