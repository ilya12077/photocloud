import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from app.db import DB, ThumbStore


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
