import ast
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

from app.db import DB, ThumbStore
from test_offline import ROOT, production_function


class CacheAuditTests(unittest.TestCase):
    def test_digest_detects_damage_and_preserves_good_data(self):
        with tempfile.TemporaryDirectory() as folder:
            db=DB(Path(folder)/"db.sqlite")
            thumbs=ThumbStore(Path(folder)/"thumbs.db")
            try:
                thumbs.put("one","webp:400:72",b"good")
                thumbs.put("two","webp:400:72",b"good")
                db.vthumb_put("v","webp",b"video")
                db.vthumb_put("audio","audio",b"")
                db.upload_preview_put("id","sha","webp:400:72",b"upload")
                thumbs._q("UPDATE thumbs SET data=? WHERE key=?", (b"bad","two"))
                db.run("UPDATE upload_previews SET data=?", (b"changed",))
                validate=Mock(return_value=True)
                self.assertEqual(thumbs.audit_thumbnails(validate),1)
                self.assertEqual(db.audit_thumbnails(validate),1)
                self.assertEqual(thumbs.get("one","webp:400:72"),b"good")
                self.assertIsNone(thumbs.get("two","webp:400:72"))
                self.assertEqual(db.vthumb_get("v","webp"),b"video")
                self.assertEqual(db.vthumb_get("audio","audio"),b"")
                validate.assert_not_called()
            finally:
                thumbs.con.close()
                db.con.close()

    def test_legacy_rows_are_validated_and_worker_failure_does_not_delete(self):
        with tempfile.TemporaryDirectory() as folder:
            db=DB(Path(folder)/"db.sqlite")
            try:
                db.run("INSERT INTO vthumbs(key,fmt,data) VALUES(?,?,?)",("v","webp",b"legacy"))
                with self.assertRaises(ConnectionError):
                    db.audit_thumbnails(Mock(side_effect=ConnectionError("offline")))
                self.assertEqual(db.vthumb_get("v","webp"),b"legacy")
                valid=Mock(return_value=True)
                self.assertEqual(db.audit_thumbnails(valid),0)
                valid.assert_called_once_with(b"legacy","webp")
                valid.reset_mock()
                self.assertEqual(db.audit_thumbnails(valid),0)
                valid.assert_not_called()
            finally:
                db.con.close()


class VerificationScheduleTests(unittest.TestCase):
    def setUp(self):
        tree = ast.parse((ROOT / "app/main.py").read_text(encoding="utf-8"))
        node = next(n for n in tree.body if isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "VERIFY_EVERY"
                            for t in n.targets))
        scope = {}
        exec(compile(ast.Module(body=[node], type_ignores=[]), "app/main.py", "exec"), scope)
        self.interval = scope["VERIFY_EVERY"]
        self.assertEqual(self.interval, 90 * 86400)

    def test_cache_audit_due_at_ninety_days(self):
        last = 1000
        now = SimpleNamespace(value=last + self.interval - 1)
        submit = Mock()
        audit = Mock()
        tick = production_function("app/main.py", "_cache_audit_tick", globals_=dict(
            VERIFY_EVERY=self.interval, time=SimpleNamespace(time=lambda: now.value),
            db=SimpleNamespace(kv_get=lambda key: str(last), kv_set=Mock()),
            library=SimpleNamespace(built_at=1), _thumb_pass={},
            processing=SimpleNamespace(submit=submit), _audit_saved_thumbnails=audit))
        tick()
        submit.assert_not_called()
        now.value += 1
        tick()
        tick()
        submit.assert_called_once_with("cache-audit", audit)

    def test_original_verification_due_at_ninety_days(self):
        last = 1000
        now = SimpleNamespace(value=last + self.interval - 60)
        values = {"verify_last": str(last)}
        library = SimpleNamespace(state="ready", hash_busy=lambda: False,
                                  built_at=1, start_verify=Mock(return_value=True))
        storage = object()
        tick = production_function("app/main.py", "_verify_tick", globals_=dict(
            VERIFY_EVERY=self.interval, _verify_checked=0, _verify_attempt=None,
            time=SimpleNamespace(time=lambda: now.value), tokens=SimpleNamespace(any=lambda: True),
            library=library, storage=storage,
            db=SimpleNamespace(kv_get=values.get, kv_set=values.__setitem__)))
        tick()
        library.start_verify.assert_not_called()
        self.assertNotIn("verify_since", values)
        now.value += 60
        tick()
        self.assertEqual(values["verify_since"], str(now.value))
        library.start_verify.assert_called_once_with(storage, float(now.value))
