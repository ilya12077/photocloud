import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from app.db import DB
from app.processing import ProcessingQueue
from test_offline import production_function


class AutomaticThumbnailTests(unittest.TestCase):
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
