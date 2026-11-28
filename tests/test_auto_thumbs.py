import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from test_offline import production_function


class AutomaticThumbnailTests(unittest.TestCase):
    def test_runs_without_ui_and_retries_only_after_interval_or_new_index(self):
        def job():
            return SimpleNamespace(thread=None,stop=Mock(),state="done")
        pt,vt=job(),job()
        library=SimpleNamespace(by_id={"a":object()},built_at=10,state="ready")
        pc=SimpleNamespace(up=True)
        threads=[]
        def thread(**kwargs):
            t=Mock()
            t.is_alive.return_value=False
            threads.append(t)
            return t
        now=SimpleNamespace(value=1000)
        scope=dict(PC=pc,library=library,PT=pt,VT=vt,FFMPEG=True,
                   _pthumbs_run=Mock(),_vthumbs_run=Mock(),_pkind=lambda k:k,
                   _thumb_pass={},threading=SimpleNamespace(Thread=thread),
                   time=SimpleNamespace(monotonic=lambda:now.value))
        tick=production_function("app/main.py","_auto_thumbs_tick",globals_=scope)
        tick()
        self.assertEqual(len(threads),2)
        for t in threads:
            t.start.assert_called_once()
        tick()
        self.assertEqual(len(threads),2)
        now.value+=31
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
