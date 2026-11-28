"""Fault-injection regressions against production functions and real SQLite/files.

No live user archive, SMB share, TPM or production credentials are used.
"""
import asyncio
import hashlib
import io
import logging
from pathlib import Path
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, AsyncMock

from app.db import DB
from app.pending import PendingCatalogue, state_path
from app.library import Photo
from test_offline import production_function


class UploadConnectionTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.db = DB(self.root / "server.db")
        self.db.run("CREATE TABLE archive_events(id TEXT PRIMARY KEY,at REAL,kind TEXT,src TEXT,dst TEXT,received REAL)")
        self.addCleanup(self.db.con.close)
        self.cat = PendingCatalogue(self.db)
        self.data = b"original photo bytes"
        self.item = {"id":"a"*32, "sha":hashlib.sha256(self.data).hexdigest(),
                     "state":"ready","created":1, "name":"pic.jpg","folder":"Album",
                     "size":len(self.data),"mtime":1700000000}
        self.cat.remember([self.item])

    def test_interrupted_smb_refresh_keeps_catalogue_and_metadata(self):
        self.cat.save_details(self.item["id"],self.item["sha"],123,{"width":10})
        queue = SimpleNamespace(mu=threading.RLock(),
                                verified_list=Mock(side_effect=[ConnectionError("SMB reset"),[self.item]]))
        sync = production_function("app/main.py","_sync_pending",globals_={
            "upload_queue":queue,"pending_catalogue":self.cat,"db":self.db})
        with self.assertRaises(ConnectionError):
            sync()
        self.assertEqual(self.cat.items()[0]["taken"],123)
        self.assertEqual(sync()[0]["id"],self.item["id"])
        self.assertTrue(self.cat.items()[0]["info_ready"])

    def test_disconnect_during_index_import_retries_without_losing_state(self):
        ident,sha = self.item["id"],self.item["sha"]
        source,dst = state_path(ident,sha),"Album/pic.jpg"
        self.db.starred_put("admin",[source])
        self.db.hidden_put("admin",[source])
        self.db.groups_set("admin","group",[source,"other.jpg"],source)
        self.db.run("INSERT INTO upload_imports VALUES(?,?,?,?,?,?)",
                    (ident,sha,dst,len(self.data),1700000000,1))
        self.cat.confirm(ident,sha,dst,len(self.data),1700000000)
        p = Photo("abcdefgh",dst,1,"pic.jpg",len(self.data),1700000000,".jpg")
        storage = SimpleNamespace(open=Mock(side_effect=[ConnectionError("SMB lost"),io.BytesIO(self.data)]),
                                  file_stamp=lambda _: (len(self.data),1700000000))
        thumb, details = Mock(), Mock()
        finish = production_function("app/main.py","_finish_upload_imports",globals_={
            "db":self.db,"pending_catalogue":self.cat,"storage":storage,
            "mine":SimpleNamespace(mu=threading.Lock(),reload=Mock()),
            "library":SimpleNamespace(cache=SimpleNamespace(get=lambda _:123)),
            "_promote_upload_preview":thumb,"_promote_upload_details":details,
            "hashlib":hashlib,"log":logging.getLogger("test")})
        with self.assertLogs("test",level="ERROR"):
            finish([p])
        self.assertIn(source,self.db.starred_load()["admin"])
        self.assertEqual(len(self.db.run("SELECT * FROM upload_imports")),1)
        thumb.assert_not_called()
        finish([p])
        self.assertEqual(self.db.starred_load()["admin"],{dst})
        self.assertIn(dst,self.db.hidden_load()["admin"])
        self.assertEqual(self.db.groups_load()["admin"][dst],("group",True))
        self.assertEqual(self.db.hash_get(p.cache_key()),sha)
        self.assertEqual(self.db.run("SELECT * FROM upload_imports"),[])
        self.assertEqual(p.taken,123)
        finish([p])
        thumb.assert_called_once()

    def test_cached_pending_thumbnail_and_info_require_no_pc_connection(self):
        from fastapi import HTTPException
        ident,sha = self.item["id"],self.item["sha"]
        self.cat.save_details(ident,sha,123,{"width":10})
        self.db.run("INSERT INTO upload_previews(id,sha,kind,data) VALUES(?,?,?,?)",(ident,sha,"webp:400:72",b"stored"))
        async def thread(fn,*args):
            return fn(*args)
        async def photo(_ident,offline=False):
            self.assertTrue(offline)
            return self.cat.get(_ident),SimpleNamespace(video=False)
        pc = SimpleNamespace(is_up=AsyncMock(return_value=False))
        ns = dict(_pending_photo=photo,_pending_variant=lambda _: (400,72,"webp:400:72"),
                  S=SimpleNamespace(image_format="webp"),thumb_cache=SimpleNamespace(get=lambda _:None,put=Mock()),
                  db=self.db,run_in_threadpool=thread,PC=pc,HTTPException=HTTPException,
                  pending_catalogue=self.cat,json=__import__("json"))
        thumb=production_function("app/main.py","_pending_thumb",globals_=ns)
        info=production_function("app/main.py","_pending_details",globals_=ns)
        async def check():
            self.assertEqual(await thumb(ident),b"stored")
            self.assertEqual(await info(ident),{"width":10})
        asyncio.run(check())
        pc.is_up.assert_not_called()

    def test_receipt_replayed_after_server_restart_without_touching_original(self):
        # The HTTP response is assumed lost after durable confirmation.
        # New handler instance has no in-memory upload_queue.done entry.
        from fastapi import HTTPException
        ident,sha = self.item["id"],self.item["sha"]
        dst="Album/pic.jpg"
        self.db.run("INSERT INTO upload_imports VALUES(?,?,?,?,?,?)",
                    (ident,sha,dst,len(self.data),1700000000,1))
        self.cat.confirm(ident,sha,dst,len(self.data),1700000000)
        reopened=DB(self.root/"server.db")
        self.addCleanup(reopened.con.close)
        async def thread(fn,*args):
            return fn(*args)
        queue=SimpleNamespace(get=lambda _:None,done={})
        req=SimpleNamespace(body={"id":ident,"destination":dst})
        endpoint=production_function("app/main.py","pc_upload_complete",globals_={
            "app":SimpleNamespace(post=lambda *a,**kw:lambda f:f),
            "Depends":lambda _:None,"require_pc":None,
            "_pc_json":lambda r:r.body,"run_in_threadpool":thread,
            "upload_queue":queue,"pending_catalogue":PendingCatalogue(reopened),
            "re":__import__("re"),"db":reopened,
            "JSONResponse":lambda x:x,"no_store":lambda x:x,"HTTPException":HTTPException})
        self.assertTrue(asyncio.run(endpoint(req))["already"])
        req.body["destination"]="Album/other.jpg"
        with self.assertRaises(HTTPException) as failure:
            asyncio.run(endpoint(req))
        self.assertEqual(failure.exception.status_code,404)


    def test_receipt_and_index_event_are_atomic_before_manifest_removal(self):
        import sqlite3
        ident,sha=self.item["id"],self.item["sha"]
        dst="Album/pic.jpg"
        self.cat.save_details(ident,sha,123,{"width":10})
        self.db.starred_put("admin",[state_path(ident,sha)])
        self.db.run("CREATE TRIGGER reject_event BEFORE INSERT ON archive_events BEGIN SELECT RAISE(ABORT,'crash'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.cat.commit_verified(ident,sha,dst,len(self.data),1700000000)
        self.assertIsNone(self.cat.receipt(ident))
        self.assertIsNotNone(self.cat.get(ident))
        self.assertEqual(self.db.run("SELECT * FROM upload_imports"),[])
        self.db.run("DROP TRIGGER reject_event")
        self.cat.commit_verified(ident,sha,dst,len(self.data),1700000000)
        restarted=DB(self.root/"server.db")
        self.addCleanup(restarted.con.close)
        cat=PendingCatalogue(restarted)
        self.assertEqual(cat.receipt(ident),dst)
        cat.remember([self.item],complete=True) # manifest survived server shutdown
        self.assertEqual(cat.items(),[])
        cat.commit_verified(ident,sha,dst,len(self.data),1700000000)
        self.assertEqual(len(restarted.run("SELECT * FROM archive_events")),1)
        self.assertEqual(len(restarted.run("SELECT * FROM upload_imports")),1)
        self.assertIn(state_path(ident,sha),restarted.starred_load()["admin"])
