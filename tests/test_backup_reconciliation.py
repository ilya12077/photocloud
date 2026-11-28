from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

from app.db import DB
from test_offline import production_function


class ReconciliationTests(unittest.TestCase):
    def test_partial_and_unhashed_moves(self):
        plan = production_function("backup/photocloud_backup.pyw", "_plan", "Engine")
        local = {"old": (7, 1, "hash")}
        target = ["new", 7, 2, 1, "hash", 0]
        moves, copies, _, deletes, _ = plan(SimpleNamespace(), {"new": target}, local, False)
        self.assertEqual((moves, copies, deletes), ([], [("old", "new")], ["old"]))
        target[4] = None
        self.assertEqual(plan(SimpleNamespace(), {"new": target}, local)[3], [])
        target[4] = "hash"
        self.assertEqual(plan(SimpleNamespace(), {"new": target}, local)[0], [("old", "new")])

    def test_report_is_atomic_and_replay_safe(self):
        with tempfile.TemporaryDirectory() as folder:
            db = DB(Path(folder) / "server.db")
            db.run("CREATE TABLE backup_deleted(path TEXT PRIMARY KEY, at REAL)")
            db.marks_put([("a", "a\x007\x001", "hash")], "admin")
            item = dict(path="a", size=7, mtime=1, sha="hash", at=db.marks_rows()[0][-1])
            db.run("CREATE TRIGGER fail BEFORE DELETE ON delete_marks BEGIN SELECT RAISE(ABORT,'test'); END")
            import sqlite3
            with self.assertRaises(sqlite3.IntegrityError):
                db.finish_deletions([item])
            self.assertEqual(db.run("SELECT * FROM backup_deleted"), [])
            db.run("DROP TRIGGER fail")
            self.assertEqual(db.finish_deletions([item]), ["a"])
            self.assertEqual(db.finish_deletions([item]), [])
            db.marks_put([("a", "a\x007\x001", "hash")], "admin")
            self.assertEqual(db.finish_deletions([item]), [])
            db.con.close()

    def test_restart_retries_missing_file_after_lost_response(self):
        import json
        import sqlite3
        from contextlib import closing
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cfg = SimpleNamespace(server="test", root=folder, client_id="pc")
            journal = production_function("pc/photocloud_pc.pyw", "_journal", "App",
                dict(json=json, sqlite3=sqlite3, closing=closing, app_dir=lambda: root))
            item = dict(path="a.jpg", size=7, sha="hash", at=1, mtime=2)
            journal(SimpleNamespace(cfg=cfg), [item])
            restarted = Mock()
            restarted.cfg = cfg
            restarted._pending = False
            restarted._pending_deletions.side_effect = lambda: journal(restarted)
            restarted._journal.side_effect = lambda *a, **k: journal(restarted, *a, **k)
            restarted.api.call.return_value.status_code = 200
            restarted.api.call.return_value.json.side_effect = lambda: {"items": [item.copy()]}
            load = production_function("pc/photocloud_pc.pyw", "_load", "App",
                dict(Path=Path, check_file=lambda *_: ("missing", None, "")))
            restarted._report.side_effect = [ConnectionError(), 1]
            with self.assertRaises(ConnectionError):
                load(restarted)
            self.assertEqual(journal(restarted), [item])
            load(restarted)
            self.assertEqual(journal(restarted), [])

    def test_disk_move_committed_before_database_recovers_offline(self):
        import hashlib
        import threading
        import os
        from unittest.mock import Mock
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            old, new = root / "a", root / "b"
            old.write_bytes(b"photo")
            old.rename(new)
            engine = Mock()
            engine._fmu = threading.Lock()
            engine._arch.side_effect = lambda p: root / p
            engine._sha.side_effect = lambda p: hashlib.sha256(p.read_bytes()).hexdigest()
            engine.db.pending.return_value = ["a", "b"]
            recover = production_function("backup/photocloud_backup.pyw", "_recover_pending", "Engine",
                                          dict(os=os, lp=str))
            recover(engine)
            engine.db.drop.assert_called_once_with("a")
            engine.db.put.assert_called_once_with("b", 5, int(new.stat().st_mtime), engine._sha(new))
            self.assertEqual(engine.db.journal.call_count, 2)


    def test_replicator_resumes_after_http_stream_break_inside_frame(self):
        import httpx
        import threading
        import zlib
        from unittest.mock import Mock
        class PcOff(Exception):
            pass
        class Stream(httpx.SyncByteStream):
            def __init__(self, chunks, interrupted=False):
                self.chunks, self.interrupted = chunks, interrupted
            def __iter__(self):
                yield from self.chunks
                if self.interrupted:
                    raise httpx.ReadError("network disconnected")
        def frame(data):
            payload=zlib.compress(data)
            return b"\x01"+len(payload).to_bytes(4,"big")+payload
        import random
        rng = random.Random(17)
        a,b = rng.randbytes(48*1024),rng.randbytes(48*1024)
        first,second = frame(a),frame(b)
        starts = []
        def reply(req):
            offset=int(req.url.params["start"])
            starts.append(offset)
            headers={"x-pc-frames":"1","x-start":str(offset)}
            if offset==0:
                return httpx.Response(200,headers=headers,
                    stream=Stream([first+second[:24*1024]],interrupted=True))
            self.assertEqual(offset,len(a))
            self.assertEqual(req.headers["range"],f"bytes={len(a)}-")
            return httpx.Response(206,headers=headers,stream=Stream([second]))
        with tempfile.TemporaryDirectory() as folder, httpx.Client(transport=httpx.MockTransport(reply)) as client:
            target=Path(folder)/"media.part"
            api=SimpleNamespace(c=client,base="https://archive.test")
            from urllib.parse import quote
            stream=production_function("backup/photocloud_backup.pyw","stream","Api",
                dict(quote=quote,httpx=httpx,STALL_LIMIT=30))
            api.stream=lambda rel,have:stream(api,rel,have)
            frames=production_function("backup/photocloud_backup.pyw","_frames","Engine",
                dict(lp=str,zlib=zlib,httpx=httpx,PcOff=PcOff))
            fetch=production_function("backup/photocloud_backup.pyw","_fetch","Engine",
                dict(PcOff=PcOff))
            def engine():
                e=SimpleNamespace(api=api,_thr=Mock(),halt=threading.Event(),
                    _halted=lambda:False,_wire=Mock(),_progress=Mock())
                e._frames=lambda *args:frames(e,*args)
                return e
            with self.assertRaises(PcOff):
                fetch(engine(),"Album/photo.jpg",target,0,len(a+b))
            self.assertEqual(target.read_bytes(),a)
            # New engine instance, same on-disk partial file, no shared RAM.
            fetch(engine(),"Album/photo.jpg",target,target.stat().st_size,len(a+b))
            self.assertEqual(target.read_bytes(),a+b)
            self.assertEqual(starts,[0,len(a)])
