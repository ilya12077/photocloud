"""Cross-component upload recovery: production PC journal, upload queue,
server handlers and real SQLite/files, with an in-process HTTP boundary.
No live archive or credentials are used.
"""
import asyncio
import datetime
import hashlib
import logging
import os
from pathlib import Path
import re
import runpy
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import HTTPException

from app.db import DB
from app.pending import PendingCatalogue, state_path
from app.library import Library
from app.storage import LocalStorage
from app.uploads import UploadQueue, destination_folder, media_name
from test_offline import ROOT, production_function
from app.public_errors import public_error, FILE_ERRORS


class UploadLifecycleIntegrationTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.archive = self.root / "archive"
        self.archive.mkdir()
        (self.archive / "Restored").mkdir()
        self.profile = self.root / "profile"
        self.profile.mkdir()
        self.cfg = SimpleNamespace(root=str(self.archive),
                                   server="https://archive.test", client_id="test-agent")
        self.data = b"original photo bytes"
        self.restart_server()
        started = self.queue.start("admin", "photo.jpg", "Album", len(self.data), 1700000000)
        self.ident = started["id"]
        self.queue.chunk(self.ident, "admin", 0, self.data[:5])
        self.queue.chunk(self.ident, "admin", 5, self.data[5:])
        self.item = self.queue.finish(self.ident, "admin")
        self.cat.remember([self.item])
        self.source = self.archive / "Restored" / self.item["staged"]
        self.destination = self.archive / "Album" / "photo.jpg"
        self.restart_client()
        self.fault = None
        self.requests = []
        self.api = SimpleNamespace(call=self.request)

    def restart_server(self):
        if hasattr(self, "db"):
            self.db.con.close()
        self.db = DB(self.root / "server.sqlite")
        self.addCleanup(self.db.con.close)
        self.db.run("CREATE TABLE IF NOT EXISTS archive_events(id TEXT PRIMARY KEY,at REAL,kind TEXT,src TEXT,dst TEXT,received REAL)")
        self.cat = PendingCatalogue(self.db)
        self.storage = LocalStorage(str(self.archive))
        self.queue = UploadQueue(SimpleNamespace(local=True, enabled=True, storage=self.storage))
        self.library = Library(datetime.timezone.utc, db=self.db)
        self.library.background_submit = lambda *a: None
        self.library.snapshot = self.root / "index.json.gz"

        async def thread(fn, *args, **kwargs):
            return fn(*args)

        self.mismatch = Mock()
        scope = dict(_hash_mismatch=self.mismatch, public_error=public_error, FILE_ERRORS=FILE_ERRORS, app=SimpleNamespace(post=lambda *a, **kw: lambda f: f),
                     Depends=lambda _: None, require_pc=None, _pc_json=lambda r: r.body,
                     run_in_threadpool=thread, on_pc=thread, upload_queue=self.queue,
                     pending_catalogue=self.cat, db=self.db, storage=self.storage,
                     mine=SimpleNamespace(mu=threading.RLock(), reload=Mock()), re=re, Path=Path,
                     library=self.library, _by_rel=lambda rel: next((p for p in self.library.by_id.values() if p.rel == rel), None),
                     _promote_upload_preview=Mock(), _promote_upload_details=Mock(),
                     hashlib=hashlib, HTTPException=HTTPException,
                     JSONResponse=lambda x: x, no_store=lambda x: x,
                     destination_folder=destination_folder, media_name=media_name,
                     _pending_thumb=AsyncMock(), _pending_details=AsyncMock(),
                     log=logging.getLogger(__name__), audit=Mock(), ip_of=lambda _: "",
                     archive_scan=SimpleNamespace(note=Mock()), _notify=Mock(),
                     clean=lambda s, _: s)
        # Dispatch to real endpoint bodies; only the transport and unrelated
        # thumbnail/notification services are substituted.
        self.complete = production_function("app/main.py", "pc_upload_complete", globals_=scope)
        self.discard = production_function("app/main.py", "pc_upload_discard", globals_=scope)
        self.reserve = production_function("app/main.py", "pc_upload_reserve", globals_=scope)
        self.release = production_function("app/main.py", "pc_upload_release", globals_=scope)
        self.library.before_publish = production_function("app/main.py", "_finish_upload_imports", globals_=scope)

    def restart_client(self):
        with patch.object(sys, "excepthook"):
            self.client = runpy.run_path(str(ROOT / "pc/photocloud_pc.pyw"))
        # Redirect the actual persistent journal to an isolated profile.
        self.client["resume_upload"].__globals__["app_dir"] = lambda: self.profile

    def request(self, method, path, body):
        self.assertEqual(method, "POST")
        self.requests.append((path, dict(body)))
        if self.fault == "before_commit" and path.endswith("/complete"):
            raise ConnectionError("request lost before server")
        if self.fault == "tamper_before_commit" and path.endswith("/complete"):
            self.destination.write_bytes(b"x" * len(self.data))
        endpoint = {"/api/pc/uploads/complete": self.complete,
                    "/api/pc/uploads/discard": self.discard,
                    "/api/pc/uploads/reserve": self.reserve,
                    "/api/pc/uploads/release": self.release}[path]
        try:
            result = asyncio.run(endpoint(SimpleNamespace(body=body)))
        except HTTPException as error:
            return httpx.Response(error.status_code, json={"detail": error.detail})
        if self.fault == "after_commit" and path.endswith("/complete"):
            raise ConnectionError("response lost after server commit")
        if self.fault == "tamper_after_ack" and path.endswith("/complete"):
            stamp = self.destination.stat()
            self.destination.write_bytes(b"x" * len(self.data))
            os.utime(self.destination, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        return httpx.Response(200, json=result)

    def resume(self):
        return self.client["resume_upload"](self.cfg, self.api, self.item)

    def journal(self):
        return self.client["upload_journal"](self.cfg)

    def assert_recovered(self):
        self.assertEqual(self.destination.read_bytes(), self.data)
        self.assertFalse(self.source.exists())
        self.assertEqual(list(self.destination.parent.iterdir()), [self.destination])
        self.assertEqual(self.journal(), [])
        self.assertEqual(self.cat.receipt(self.ident), "Album/photo.jpg")
        self.assertEqual(len(self.db.run("SELECT * FROM archive_events")), 1)
        self.assertEqual(len(self.db.run("SELECT * FROM upload_imports")), 1)

    def test_disconnect_before_server_commit_then_both_restart(self):
        self.fault = "before_commit"
        with self.assertRaises(ConnectionError):
            self.resume()
        self.assertFalse(self.source.exists())
        self.assertEqual(self.destination.read_bytes(), self.data)
        self.assertIsNone(self.cat.receipt(self.ident))
        self.assertEqual(len(self.journal()), 1)
        self.restart_server()
        self.restart_client()
        self.fault = None
        self.client["retry_approved_uploads"](self.cfg, self.api)
        self.assert_recovered()

    def test_lost_ack_after_commit_then_both_restart(self):
        self.fault = "after_commit"
        with self.assertRaises(ConnectionError):
            self.resume()
        self.assertEqual(self.cat.receipt(self.ident), "Album/photo.jpg")
        self.assertFalse(self.source.exists())
        self.assertEqual(len(self.journal()), 1)
        self.restart_server()
        self.restart_client()
        self.fault = None
        self.client["retry_approved_uploads"](self.cfg, self.api)
        self.assert_recovered()
        complete = [r for r in self.requests if r[0].endswith("/complete")]
        self.assertEqual(complete[0], complete[1])

    def test_destination_corruption_after_ack_detected_at_next_scan(self):
        self.fault = "tamper_after_ack"
        self.resume()
        self.assertFalse(self.source.exists())
        self.assertEqual(self.journal(), [])
        self.restart_server()
        self.scan()
        self.mismatch.assert_called_once()
        photo, expected, actual = self.mismatch.call_args.args
        self.assertEqual(photo.rel, "Album/photo.jpg")
        self.assertEqual(expected, self.item["sha"])
        self.assertEqual(actual, hashlib.sha256(self.destination.read_bytes()).hexdigest())
        self.assertEqual(self.db.hashes_load()[photo.cache_key()], expected)

    def test_marked_upload_cannot_be_confirmed_and_discard_spares_archive(self):
        self.cat.mark([self.ident], "admin", True)
        with self.assertRaises(self.client["ServerError"]):
            self.resume()
        self.assertIsNone(self.cat.receipt(self.ident))
        self.assertEqual(self.source.read_bytes(), self.data)
        self.assertFalse(self.destination.exists())
        # The archive file must not be deleted even if its name and hash match.
        self.destination.parent.mkdir(exist_ok=True)
        self.destination.write_bytes(self.data)
        response = self.request("POST", "/api/pc/uploads/discard",
                                {"items": [{"id": self.ident, "sha": self.item["sha"],
                                            "delete_at": self.cat.marks()[self.ident]["delete_at"]}]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["deleted"], [self.ident])
        self.assertEqual(self.db.run("SELECT sha FROM sync_deleted"), [(self.item["sha"],)])
        self.assertFalse(self.source.exists())
        self.assertEqual(self.destination.read_bytes(), self.data)


    def test_new_copy_changed_before_local_cleanup_preserves_source_and_journal(self):
        record = self.client["prepare_upload"](self.cfg, self.item, api=self.api)
        self.destination.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "файл в галерее изменился"):
            self.client["finish_upload"](self.cfg, record)
        self.assertEqual(self.source.read_bytes(), self.data)
        self.assertEqual(len(self.journal()), 1)
        self.assertIsNone(self.cat.receipt(self.ident))
        self.restart_server()
        self.restart_client()
        self.destination.write_bytes(self.data)
        self.resume()
        self.assert_recovered()

    def test_server_hash_mismatch_keeps_pending_report_without_receipt(self):
        # An indexed original must pass server-side SHA verification before ACK.
        self.destination.parent.mkdir()
        self.destination.write_bytes(self.data)
        self.assertIn("Album/photo.jpg", self.scan())
        self.fault = "tamper_before_commit"
        with self.assertRaises(self.client["ServerError"]):
            self.resume()
        self.assertIsNone(self.cat.receipt(self.ident))
        self.assertFalse(self.source.exists())
        self.assertEqual(len(self.journal()), 1)
        self.assertEqual(self.db.run("SELECT * FROM archive_events"), [])
        self.restart_server()
        self.restart_client()
        self.destination.write_bytes(self.data)
        self.fault = None
        self.resume()
        self.assert_recovered()

    def test_interruption_after_reservation_before_recording_destination(self):
        globals_ = self.client["resume_upload"].__globals__
        journal = globals_["upload_journal"]

        def interrupted(cfg, item=None, destination=None, remove=False):
            if destination is not None:
                raise OSError("journal write interrupted before file copy")
            return journal(cfg, item, destination, remove)

        with patch.dict(globals_, {"upload_journal": interrupted}):
            with self.assertRaises(OSError):
                self.resume()
        self.assertFalse(self.destination.exists())
        self.assertTrue(self.source.exists())
        self.assertIsNone(self.journal()[0][1])
        self.assertIsNone(self.cat.receipt(self.ident))
        self.restart_server()
        self.restart_client()
        self.client["retry_approved_uploads"](self.cfg, self.api)
        self.assert_recovered()

    def test_collision_after_reservation_releases_path_and_retries(self):
        link = os.link

        def collide(source, destination):
            Path(destination).write_bytes(b"unrelated same size".ljust(len(self.data), b"x")[:len(self.data)])
            link(source, destination)

        with patch.object(os, "link", side_effect=collide):
            with self.assertRaises(FileExistsError):
                self.resume()
        other = self.destination.read_bytes()
        self.assertNotEqual(other, self.data)
        self.assertIsNone(self.cat.reservation(self.ident))
        self.assertIsNone(self.journal()[0][1])
        self.assertEqual(self.resume(), "Album/photo (2).jpg")
        self.assertEqual(self.destination.read_bytes(), other)
        self.assertEqual(self.destination.with_name("photo (2).jpg").read_bytes(), self.data)

    def test_release_rejects_already_copied_unconfirmed_file(self):
        self.fault = "before_commit"
        with self.assertRaises(ConnectionError):
            self.resume()
        self.fault = None
        r = self.request("POST", "/api/pc/uploads/release", {
            "id": self.ident, "sha": self.item["sha"], "destination": "Album/photo.jpg"})
        self.assertEqual(r.status_code, 409)
        self.assertIsNotNone(self.cat.reservation(self.ident))
        self.assertNotIn("Album/photo.jpg", self.scan())

    def test_normal_transfer_reads_back_written_file_once(self):
        globals_ = self.client["resume_upload"].__globals__
        digest = Mock(wraps=globals_["restore_digest"])
        with patch.dict(globals_, {"restore_digest": digest}):
            self.resume()
        digest.assert_called_once()
        checked = digest.call_args.args[0]
        self.assertEqual(checked.parent, self.destination.parent)
        self.assertEqual(checked.suffix, ".tmp")
        self.assert_recovered()

    def test_batch_isolates_failure_and_confirms_valid_file(self):
        other = self.queue.start("admin", "other.jpg", "Album", len(self.data), 1700000000)
        self.queue.chunk(other["id"], "admin", 0, self.data)
        other = self.queue.finish(other["id"], "admin")
        self.cat.remember([other])
        self.cat.mark([other["id"]], "admin", True)
        done, errors = self.client["move_upload_batch"](self.cfg, self.api, [self.item,other])
        self.assertEqual([it["id"] for it in done], [self.ident])
        self.assertEqual([it["id"] for it,_ in errors], [other["id"]])
        complete = [r for r in self.requests if r[0].endswith("/complete")]
        self.assertEqual(len(complete),1)
        self.assertEqual(complete[0][1]["id"], self.ident)
        self.assertEqual(self.cat.receipt(self.ident),"Album/photo.jpg")
        self.assertIsNone(self.cat.receipt(other["id"]))
        self.assertTrue((self.archive/"Restored"/other["staged"]).exists())
        self.assertFalse(self.source.exists())

    def test_progress_finishes_before_background_delivery(self):
        stages = []
        done, errors = self.client["move_upload_batch"](
            self.cfg, self.api, [self.item],
            lambda stage, item, count: stages.append((stage, count)), defer_report=True)
        self.assertEqual((done, errors), ([self.item], []))
        self.assertLess(stages.index(("Копирование", len(self.data))),
                        stages.index(("Проверка SHA-256", len(self.data))))
        self.assertEqual(stages[-1][0], "Файл перенесён")
        self.assertFalse(self.source.exists())
        self.assertIsNone(self.cat.receipt(self.ident))
        self.assertEqual(len(self.journal()), 1)
        self.client["retry_approved_uploads"](self.cfg, self.api)
        self.assert_recovered()

    def test_upload_batches_are_bounded_by_bytes_and_count(self):
        items = [{"size":1} for _ in range(101)]
        self.assertEqual([len(x) for x in self.client["upload_batches"](items)], [50,50,1])
        items = [{"size":400*1024**2},{"size":200*1024**2},{"size":1024**3},{"size":1}]
        self.assertEqual([len(x) for x in self.client["upload_batches"](items)], [1,1,1,1])


    def scan(self):
        self.assertTrue(self.library.start_build(self.storage))
        self.library._thread.join(5)
        self.assertFalse(self.library._thread.is_alive())
        self.assertEqual(self.library.state, "ready")
        return {p.rel for p in self.library.by_id.values()}

    def test_index_excludes_unconfirmed_copy_even_after_restart(self):
        source_key = state_path(self.ident, self.item["sha"])
        self.db.hidden_put("admin", [source_key])
        self.db.starred_put("admin", [source_key])
        self.db.groups_set("admin", "stack", [source_key, "other.jpg"], source_key)
        self.fault = "before_commit"
        with self.assertRaises(ConnectionError):
            self.resume()
        self.assertTrue(self.destination.exists())
        self.assertNotIn("Album/photo.jpg", self.scan())
        self.restart_server()
        self.restart_client()
        self.assertNotIn("Album/photo.jpg", self.scan())
        self.fault = None
        self.client["retry_approved_uploads"](self.cfg, self.api)
        self.assertIn("Album/photo.jpg", self.scan())
        self.assertIn("Album/photo.jpg", self.db.hidden_load()["admin"])
        self.assertIn("Album/photo.jpg", self.db.starred_load()["admin"])
        self.assertEqual(self.db.groups_load()["admin"]["Album/photo.jpg"], ("stack", True))

    def test_mark_changed_after_client_selection_cannot_delete(self):
        self.cat.mark([self.ident], "admin", True)
        entry = {"id": self.ident, "sha": self.item["sha"],
                 "delete_at": self.cat.marks()[self.ident]["delete_at"]}
        self.cat.mark([self.ident], "admin", False)
        result = self.request("POST", "/api/pc/uploads/discard", {"items": [entry]})
        self.assertEqual(result.json()["deleted"], [])
        self.assertTrue(self.source.exists())
        self.cat.mark([self.ident], "admin", True)
        result = self.request("POST", "/api/pc/uploads/discard", {"items": [entry]})
        self.assertEqual(result.json()["deleted"], [])
        self.assertTrue(self.source.exists())
        entry["delete_at"] = self.cat.marks()[self.ident]["delete_at"]
        result = self.request("POST", "/api/pc/uploads/discard", {"items": [entry]})
        self.assertEqual(result.json()["deleted"], [self.ident])

    def test_existing_indexed_identical_original_not_hidden(self):
        self.destination.parent.mkdir()
        self.destination.write_bytes(self.data)
        self.assertIn("Album/photo.jpg", self.scan())
        self.fault = "before_commit"
        with self.assertRaises(ConnectionError):
            self.resume()
        self.assertIn("Album/photo.jpg", self.scan())
        self.assertFalse(self.source.exists())
        self.assertEqual(self.destination.read_bytes(), self.data)
        self.assertEqual(len(self.journal()), 1)

    def test_legacy_discard_without_selection_revision_is_rejected(self):
        result = self.request("POST", "/api/pc/uploads/discard",
                              {"items":[{"id":self.ident,"sha":self.item["sha"]}]})
        self.assertEqual(result.status_code,400)
        self.assertTrue(self.source.exists())
