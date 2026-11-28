import tempfile
import unittest
from pathlib import Path
from app.db import DB
from app.pending import PendingCatalogue, state_path


class PendingCatalogueTests(unittest.TestCase):
    def test_persistence_reconcile_and_promotion(self):
        with tempfile.TemporaryDirectory() as root:
            db = DB(Path(root) / "db.sqlite")
            cat = PendingCatalogue(db)
            i = {"id":"a"*32,"sha":"b"*64,"state":"ready","created":1,
                 "name":"pic.jpg","folder":"Album","size":10,"mtime":1700000000}
            cat.remember([i])
            cat.save_details(i["id"],i["sha"],1700000000,{"width":123})
            cat.remember([i],complete=True)
            self.assertTrue(cat.get(i["id"])["info_ready"])
            self.assertEqual(cat.get(i["id"])["taken"],1700000000)
            db.con.close()
            db = DB(Path(root)/"db.sqlite")
            cat = PendingCatalogue(db)
            self.assertEqual(cat.items()[0]["id"],i["id"])
            db.run("INSERT INTO upload_previews(id,sha,kind,data) VALUES(?,?,?,?)",(i["id"],i["sha"],"webp:400:72",b"data"))
            db.run("INSERT INTO upload_imports VALUES(?,?,?,?,?,?)",(i["id"],i["sha"],"Album/pic.jpg",10,1700000000,1))
            cat.confirm(i["id"],i["sha"],"Album/pic.jpg",10,1700000000)
            self.assertEqual(cat.items(),[])
            self.assertEqual(cat.receipt(i["id"]),"Album/pic.jpg")
            self.assertEqual(db.run("SELECT data FROM upload_previews"),[(b"data",)])
            cat.remember([i],complete=True)
            self.assertEqual(cat.items(),[])
            db.con.close()

    def test_changed_sha_never_reuses_metadata(self):
        with tempfile.TemporaryDirectory() as root:
            db = DB(Path(root)/"db.sqlite")
            cat = PendingCatalogue(db)
            i = {"id":"a"*32,"sha":"b"*64,"state":"ready","created":1}
            cat.remember([i])
            cat.save_details(i["id"],i["sha"],10,{"width":100})
            db.run("INSERT INTO upload_previews(id,sha,kind,data) VALUES(?,?,?,?)",(i["id"],i["sha"],"t",b"old"))
            cat.remember([dict(i,sha="c"*64)],complete=True)
            self.assertIsNone(cat.get(i["id"])["taken"])
            self.assertFalse(cat.get(i["id"])["info_ready"])
            self.assertEqual(db.run("SELECT data FROM upload_previews"),[])
            db.con.close()


    def test_delete_mark_requires_matching_current_catalogue_version(self):
        with tempfile.TemporaryDirectory() as root:
            db = DB(Path(root)/"db.sqlite")
            cat = PendingCatalogue(db)
            i = {"id":"a"*32,"sha":"b"*64,"state":"ready","created":1}
            cat.remember([i])
            cat.mark([i["id"]], "admin", True)
            self.assertIn(i["id"], cat.marks())
            self.assertIsNotNone(cat.get(i["id"]))
            with self.assertRaises(ValueError):
                cat.mark([i["id"],"c"*32], "admin", False)
            self.assertIn(i["id"], cat.marks())
            cat.mark([i["id"]], "admin", False)
            self.assertEqual(cat.marks(), {})
            cat.mark([i["id"]], "admin", True)
            cat.remember([dict(i,sha="d"*64)],complete=True)
            self.assertEqual(cat.marks(), {})
            cat.mark([i["id"]], "admin", True)
            cat.drop(i["id"])
            self.assertEqual(cat.marks(), {})
            db.con.close()


    def test_confirmed_import_moves_state_without_touching_existing_marks(self):
        with tempfile.TemporaryDirectory() as root:
            db = DB(Path(root)/"db.sqlite")
            cat = PendingCatalogue(db)
            i = {"id":"a"*32,"sha":"b"*64,"state":"ready","created":1}
            cat.remember([i])
            src = state_path(i["id"],i["sha"])
            dst = "Album/pic.jpg"
            db.starred_put("admin",[src])
            db.hidden_put("admin",[src])
            db.groups_set("admin","group",[src,"other.jpg"],src)
            db.run("INSERT INTO upload_imports VALUES(?,?,?,?,?,?)",(i["id"],i["sha"],dst,10,1,1))
            cat.confirm(i["id"],i["sha"],dst,10,1)
            self.assertIn(src,db.starred_load()["admin"])
            cat.finish_import(i["id"],i["sha"],dst,True)
            self.assertEqual(db.starred_load()["admin"],{dst})
            self.assertIn(dst,db.hidden_load()["admin"])
            self.assertEqual(db.groups_load()["admin"][dst],("group",True))
            self.assertNotIn(src,db.groups_load()["admin"])
            self.assertEqual(db.marks_rows(),[])
            db.con.close()

    def test_changed_import_does_not_move_state(self):
        with tempfile.TemporaryDirectory() as root:
            db = DB(Path(root)/"db.sqlite")
            cat = PendingCatalogue(db)
            i = {"id":"a"*32,"sha":"b"*64,"state":"ready","created":1}
            cat.remember([i])
            src = state_path(i["id"],i["sha"])
            db.starred_put("admin",[src])
            cat.finish_import(i["id"],i["sha"],"other.jpg",False)
            self.assertEqual(db.starred_load(),{})
            db.con.close()
