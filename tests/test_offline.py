"""Regression tests for offline thumbnail fallback and interrupted SMB indexing.

Pure stdlib: extract the production functions with AST to avoid loading the
full production config, authentication and SMB stack on a CI runner.
"""
import ast
import asyncio
import errno
import gzip
import json
import logging
import tempfile
from pathlib import Path
from types import SimpleNamespace
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]


def production_function(path, name, owner=None, globals_=None):
    tree = ast.parse((ROOT / path).read_text(encoding="utf-8"), filename=path)
    body = tree.body
    if owner:
        body = next(n for n in body if isinstance(n, ast.ClassDef) and n.name == owner).body
    node = next(n for n in body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name)
    module = ast.Module(body=[ast.ImportFrom(module="__future__",
                           names=[ast.alias(name="annotations")], level=0), node], type_ignores=[])
    code = compile(ast.fix_missing_locations(module), path, "exec")
    scope = dict(globals_ or {})
    exec(code, scope)
    return scope[name]


class NetworkNameDeleted(OSError):
    ntstatus = 0xC00000C9


class SMBNoCredits(Exception):
    """smbprotocol.exceptions.SMBException в момент нехватки credits."""
    def __str__(self):
        return "Request requires 1 credits but only 0 credits are available"


class FakeResponse:
    def __init__(self, content, media_type, headers):
        self.body = content
        self.media_type = media_type
        self.headers = headers


class OfflineTests(unittest.TestCase):
    def thumbnail(self, kind, small=None, medium=None, video=False, memory=None):
        async def on_thread(fn, *args):
            return fn(*args)

        source = {"s": small, "t": medium}
        photo = SimpleNamespace(id="12345678", size=200, mtime=123.0, video=video,
                                cache_key=lambda: "file-key")
        cache = memory or {}
        db = SimpleNamespace(vthumb_get=lambda key, fmt: small)
        ns = {
            "Response": FakeResponse,
            "S": SimpleNamespace(image_format="webp"),
            "thumb_cache": SimpleNamespace(get=cache.get),
            "pthumbs": SimpleNamespace(get=lambda key, size: source.get(size)),
            "db": db,
            "_pkind": lambda k: k,
            "run_in_threadpool": on_thread,
            "log": logging.getLogger("test.offline"),
        }
        fn = production_function("app/main.py", "_offline_thumbnail", globals_=ns)
        return asyncio.run(fn(photo, kind))

    def test_medium_uses_saved_small_when_pc_off(self):
        r = self.thumbnail("t", small=b"small")
        self.assertEqual(r.body, b"small")
        self.assertEqual(r.headers["x-photocloud-fallback"], "s")
        self.assertEqual(r.headers["cache-control"], "private, no-store")

    def test_large_prefers_saved_medium(self):
        r = self.thumbnail("m", small=b"small", medium=b"medium")
        self.assertEqual(r.body, b"medium")
        self.assertEqual(r.headers["x-photocloud-fallback"], "t")

    def test_large_uses_memory_cache_too(self):
        r = self.thumbnail("m", memory={("t", "12345678", 123.0, 200): b"ram"})
        self.assertEqual(r.body, b"ram")

    def test_video_uses_small_cached_frame(self):
        r = self.thumbnail("m", small=b"video", video=True)
        self.assertEqual(r.body, b"video")

    def test_no_cached_thumbnail_is_unavailable(self):
        self.assertIsNone(self.thumbnail("m"))

    def test_full_preview_is_not_blurred_by_thumb_fallback(self):
        self.assertIsNone(self.thumbnail("p", small=b"small"))

    def test_network_name_deleted_is_transient(self):
        from app.storage import is_connection_error
        self.assertTrue(is_connection_error(NetworkNameDeleted("PC sleeping")))
        self.assertTrue(is_connection_error(SMBNoCredits()))
        self.assertFalse(is_connection_error(ValueError("invalid data")))

    def test_host_unreachable_is_transient_but_disk_error_is_not(self):
        from app.storage import is_connection_error
        self.assertTrue(is_connection_error(OSError(errno.EHOSTUNREACH, "No route to host")))
        self.assertFalse(is_connection_error(OSError(errno.EIO, "disk error")))
        self.assertFalse(is_connection_error(PermissionError(errno.EACCES, "access denied")))

    def test_only_expected_receive_worker_disconnect_is_filtered(self):
        from smbprotocol.exceptions import SMBConnectionClosed
        from app.storage import _smb_disconnect_filter, is_connection_error
        def record(exc, msg="SMB receive worker died (outstanding=2)", name="smbprotocol.connection"):
            return logging.LogRecord(name, logging.ERROR, __file__, 1, msg, (),
                                     (type(exc), exc, None))
        self.assertFalse(_smb_disconnect_filter.filter(record(OSError(errno.EHOSTUNREACH, "No route to host"))))
        self.assertFalse(_smb_disconnect_filter.filter(record(ConnectionResetError())))
        wrapped = SMBConnectionClosed("Connection timed out")
        wrapped.__cause__ = TimeoutError(errno.ETIMEDOUT, "socket timed out")
        self.assertTrue(is_connection_error(wrapped))
        self.assertFalse(_smb_disconnect_filter.filter(record(wrapped)))
        wrapped.__cause__ = RuntimeError("internal failure")
        self.assertTrue(_smb_disconnect_filter.filter(record(wrapped)))
        self.assertTrue(_smb_disconnect_filter.filter(record(OSError(errno.EIO, "disk error"))))
        self.assertTrue(_smb_disconnect_filter.filter(record(RuntimeError("internal failure"))))
        self.assertTrue(_smb_disconnect_filter.filter(record(ConnectionResetError(), "unrelated error")))
        self.assertTrue(_smb_disconnect_filter.filter(record(ConnectionResetError(), name="photocloud")))

    def test_host_unreachable_preserves_index_progress_snapshot_and_recovers(self):
        class Lost:
            def walk(self):
                yield ("partial.jpg", 100, 1)
                raise OSError(errno.EHOSTUNREACH, "No route to host")

        class Restored:
            def walk(self):
                yield ("new.jpg", 200, 2)

        old = object()
        snapshot_writes = []
        alerts = []
        def scan(entries):
            result = [SimpleNamespace(rel=p[0], size=p[1], mtime=p[2], live=False, video=False)
                      for p in entries]
            return result, [""]
        def publish(photos, folders):
            lib.by_id = {p.rel: p for p in photos}
        # Use the actual build function; only filesystem and post-build tasks are mocked.
        lib = SimpleNamespace(state="ready", progress=1, meta_total=5, meta_done=3,
                              attempted_at=0, built_at=123.0, retry_at=0, error="",
                              by_id={"old": old}, _scan=scan, _publish=publish,
                              before_publish=None, _save_snapshot=lambda photos: snapshot_writes.append(lib.built_at),
                              background_submit=object(), _after=lambda *args: None,
                              skipped=0)
        fn = production_function("app/library.py", "_build", owner="Library",
                                 globals_={"__package__": "app", "time": time,
                                           "log": logging.getLogger("test.offline")})
        with self.assertLogs("test.offline", level="INFO") as messages:
            fn(lib, Lost(), alerts.append)
        self.assertTrue(all("ERROR" not in msg for msg in messages.output))
        self.assertIn("сохранённый индекс: 1 файлов", messages.output[0])
        self.assertEqual(lib.state, "ready")
        self.assertEqual(lib.progress, 1)
        self.assertEqual((lib.meta_total, lib.meta_done), (5, 3))
        self.assertEqual(lib.built_at, 123.0)
        self.assertIs(lib.by_id["old"], old)
        self.assertEqual(snapshot_writes, [])
        self.assertEqual(alerts, [])
        fn(lib, Restored(), alerts.append)
        self.assertEqual(set(lib.by_id), {"new.jpg"})
        self.assertEqual(lib.state, "ready")
        self.assertEqual(lib.retry_at, 0)
        self.assertEqual(snapshot_writes, [lib.built_at])
        self.assertGreater(lib.built_at, 123.0)

    def test_snapshot_log_reports_same_counts_as_live_index(self):
        from app.library import Library
        from datetime import timezone
        with tempfile.TemporaryDirectory() as tmp:
            lib = Library(timezone.utc, db=SimpleNamespace(dates_load=lambda: {}, vthumb_keys=lambda _: set()))
            lib.snapshot = Path(tmp) / "index.json.gz"
            lib.snapshot.write_bytes(gzip.compress(json.dumps({
                "v": 2, "at": 123.0, "skipped": 0,
                "files": [["folder/live.jpg", 100, 1], ["folder/live.mov", 100, 1],
                          ["other/still.jpg", 100, 1]],
            }).encode()))
            with self.assertLogs("photocloud.library", level="INFO") as messages:
                self.assertTrue(lib.load_snapshot())
            self.assertIn("3 файлов, 3 папок, живых фото: 1", messages.output[-1])
            self.assertEqual(len(lib.by_id), 3)
            self.assertEqual(lib.built_at, 123.0)

    def test_snapshot_uses_last_success_timestamp_not_failed_attempt(self):
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "index.json.gz"
            lib = SimpleNamespace(snapshot=snapshot, built_at=123.0, attempted_at=456.0, skipped=0)
            fn = production_function("app/library.py", "_save_snapshot", owner="Library",
                                     globals_={"json": json, "gzip": gzip, "os": __import__("os"),
                                               "log": logging.getLogger("test.offline")})
            fn(lib, [SimpleNamespace(rel="old.jpg", size=100, mtime=1)])
            self.assertEqual(json.loads(gzip.decompress(snapshot.read_bytes()))["at"], 123.0)

    def test_smb_credit_shortage_retries_without_resetting_connection(self):
        from app import storage
        attempts = []
        def operation():
            attempts.append(1)
            if len(attempts) <= 3:
                raise SMBNoCredits()
            return "ok"

        gate = storage._Gate(6, 4)
        with patch.object(storage, "_gate", gate), patch.object(storage.time, "sleep"):
            self.assertEqual(storage._gated(operation), "ok")
        self.assertEqual(len(attempts), 4)
        self.assertGreater(gate.credit_limited_until, 0)
        self.assertEqual(gate.used, 0)

    def test_credits_exhausted_maintains_old_index_and_retries(self):
        def scan(entries):
            list(entries)

        class Credits:
            def walk(self):
                yield ("partial.jpg", 100, 1)
                raise SMBNoCredits()

        old = object()
        lib = SimpleNamespace(state="ready", progress=0, meta_total=0, meta_done=0,
                              attempted_at=0, retry_at=0, error="", by_id={"old": old},
                              _scan=scan, _publish=lambda *args: self.fail("partial index published"))
        alerts = []
        fn = production_function("app/library.py", "_build", owner="Library",
                                 globals_={"__package__": "app", "time": time,
                                           "log": logging.getLogger("test.offline")})
        fn(lib, Credits(), alerts.append)
        self.assertEqual(lib.state, "ready")
        self.assertIs(lib.by_id["old"], old)
        self.assertFalse(alerts)
        self.assertGreater(lib.retry_at, time.time())

    def test_interrupted_index_keeps_last_snapshot_without_alert(self):
        from app.storage import is_connection_error
        def scan(entries):
            list(entries)
            raise AssertionError("not reached")

        class Lost:
            def walk(self):
                yield ("file.jpg", 100, 1)
                raise NetworkNameDeleted("share disconnected")

        old = object()
        lib = SimpleNamespace(state="ready", progress=0, meta_total=0, meta_done=0,
                              attempted_at=0, retry_at=0, error="", by_id={"old": old},
                              _scan=scan, _publish=lambda *args: self.fail("published partial index"))
        alerts = []
        fn = production_function("app/library.py", "_build", owner="Library",
                                 globals_={"__package__": "app", "time": time,
                                           "log": logging.getLogger("test.offline")})
        fn(lib, Lost(), alerts.append)
        self.assertEqual(lib.state, "ready")
        self.assertIs(lib.by_id["old"], old)
        self.assertEqual(alerts, [])
        self.assertGreater(lib.retry_at, time.time())
        stale = production_function("app/library.py", "stale", owner="Library",
                                   globals_={"time": time})
        lib.busy = lambda: False
        self.assertFalse(stale(lib, 600))
        lib.retry_at = time.time() - 1
        self.assertTrue(stale(lib, 600))


if __name__ == "__main__":
    unittest.main()
