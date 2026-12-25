"""Exercise the real App constructor and marks loader together."""
import json
import os
from pathlib import Path
import runpy
import tempfile
import unittest
from unittest.mock import patch, Mock
from types import SimpleNamespace
import hashlib

ROOT = Path(__file__).resolve().parents[1]


class StartupTests(unittest.TestCase):
    def test_decimal_file_sizes(self):
        import ast
        path = ROOT / "pc/photocloud_pc.pyw"
        tree = ast.parse(path.read_text(encoding="utf-8"))
        func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "human")
        ns = {}
        exec(compile(ast.Module(body=[func], type_ignores=[]), str(path), "exec"), ns)
        self.assertEqual(ns["human"](1000), "1,0 КБ")
        self.assertEqual(ns["human"](1_000_000_000), "1,0 ГБ")
        self.assertEqual(ns["human"](1_048_576), "1,0 МБ")

    @unittest.skipUnless(os.name == "nt", "Windows desktop agent is tested on the required Windows runner")
    def test_paired_agent_loads_marks(self):
        import httpx
        import tkinter as tk
        from contextlib import ExitStack
        with tempfile.TemporaryDirectory() as directory, ExitStack() as stack:
            stack.enter_context(patch.dict(os.environ, {"XDG_CONFIG_HOME": directory, "USERPROFILE": directory}))
            import sys
            stack.enter_context(patch.object(sys, "excepthook"))
            module = runpy.run_path(str(ROOT / "pc/photocloud_pc.pyw"))
            cfg = module["Config"]()
            cfg.root, cfg.server, cfg.client_id = directory, "https://archive.test", "agent"
            app_class = module["App"]
            if not os.environ.get("DISPLAY") and os.name != "nt":
                stack.enter_context(patch.object(tk, "Tk"))
                stack.enter_context(patch.object(app_class, "_build"))
            app = app_class(cfg)
            stack.callback(app.root.destroy)
            stack.callback(app.check_pool.shutdown)
            stack.callback(app.thumb_pool.shutdown)
            for name in list(os.environ):
                if name.lower().endswith("_proxy"):
                    stack.enter_context(patch.dict(os.environ, {name: ""}))
            api = module["Api"](cfg, None)
            api.c.close()
            def marks(request):
                self.assertEqual(request.url.path, "/api/pc/marks")
                self.assertTrue(request.headers["x-pc-mac"])
                return httpx.Response(200, json={"items": []})
            api.c = httpx.Client(base_url=cfg.server, transport=httpx.MockTransport(marks))
            stack.callback(api.close)
            import time
            api.sid, api.skey, api.exp = "session", b"key", time.time() + 900
            app.api = api
            app.bg = Mock()  # startup check is tested independently without a UI thread
            app._load()
            callback = app.q.get_nowait()
            if not os.environ.get("DISPLAY") and os.name != "nt":
                app._show = Mock()
            callback()
            self.assertEqual(app.items, [])
            app.bg.assert_called_once_with(app._check_startup_restores)


class RestoreFilesystemTests(unittest.TestCase):
    def test_verified_replace_retry_and_tamper(self):
        import hashlib
        import sys
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'USERPROFILE': directory, 'XDG_CONFIG_HOME': directory}), patch.object(sys, 'excepthook'):
            module = runpy.run_path(str(ROOT / 'pc/photocloud_pc.pyw'))
            root = Path(directory) / 'archive'
            (root / 'Restored').mkdir(parents=True)
            dst = root / 'photo.jpg'
            dst.write_bytes(b'bad')
            os.utime(dst, (1700000000, 1700000000))
            src = root / 'Restored/photo.jpg'
            src.write_bytes(b'bad')
            item = dict(path='photo.jpg', restored='photo.jpg', size=3, mtime=1700000000,
                        sha_good=hashlib.sha256(b'new').hexdigest(), sha_bad=hashlib.sha256(b'bad').hexdigest())
            with self.assertRaises(ValueError):
                module['apply_restored'](root, item)
            self.assertEqual(dst.read_bytes(), b'bad')
            src.write_bytes(b'new')
            with patch.object(module['os'], 'replace', side_effect=PermissionError('file locked')):
                with self.assertRaises(PermissionError):
                    module['apply_restored'](root, item)
            self.assertEqual(dst.read_bytes(), b'bad')
            self.assertFalse(list(root.glob('.photocloud-restore-*')))
            self.assertTrue(module['apply_restored'](root, item))
            self.assertEqual(dst.read_bytes(), b'new')
            self.assertEqual(int(dst.stat().st_mtime), 1700000000)
            self.assertFalse(module['apply_restored'](root, item))
            self.assertFalse(list(root.glob('.photocloud-restore-*')))
            self.assertTrue(any(p.read_bytes() == b'bad' for p in (module['app_dir']() / 'replaced-originals').glob('*.bak')))


class StartupRestorePromptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import sys
        with patch.object(sys, "excepthook"):
            cls.module = runpy.run_path(str(ROOT / "pc/photocloud_pc.pyw"))

    def test_only_server_reported_sha_matching_copies_are_offered(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory)
            (archive / "Restored").mkdir()
            (archive / "Restored" / "good.jpg").write_bytes(b"good")
            (archive / "Restored" / "tampered.jpg").write_bytes(b"evil")
            (archive / "Restored" / "unannounced.jpg").write_bytes(b"good")
            reported = [
                dict(path="good.jpg", restored="good.jpg", size=4,
                     sha_good=hashlib.sha256(b"good").hexdigest()),
                dict(path="tampered.jpg", restored="tampered.jpg", size=4,
                     sha_good=hashlib.sha256(b"good").hexdigest()),
                dict(path="missing.jpg", restored="missing.jpg", size=4,
                     sha_good=hashlib.sha256(b"good").hexdigest()),
            ]
            api = Mock()
            api.call.return_value = SimpleNamespace(status_code=200, json=lambda: {"items": reported})
            app = SimpleNamespace(api=api, cfg=SimpleNamespace(root=str(archive)),
                                  ui=Mock(), _offer_startup_restores=Mock())
            self.module["App"]._check_startup_restores(app)
            api.call.assert_called_once_with("GET", "/api/pc/restored")
            app.ui.assert_called_once()
            app.ui.call_args.args[0]()
            app._offer_startup_restores.assert_called_once_with(api, str(archive), ("good.jpg",))

    def test_local_file_without_server_notice_does_not_prompt(self):
        with tempfile.TemporaryDirectory() as directory:
            archive = Path(directory)
            (archive / "Restored").mkdir()
            (archive / "Restored" / "unannounced.jpg").write_bytes(b"good")
            api = Mock()
            api.call.return_value = SimpleNamespace(status_code=200, json=lambda: {"items": []})
            app = SimpleNamespace(api=api, cfg=SimpleNamespace(root=str(archive)),
                                  ui=Mock(), _offer_startup_restores=Mock())
            self.module["App"]._check_startup_restores(app)
            app.ui.assert_not_called()

    def test_confirmation_is_required(self):
        api = Mock()
        app = SimpleNamespace(api=api, cfg=SimpleNamespace(root="archive"),
                              busy=False, apply_restores=Mock())
        with patch.object(self.module["messagebox"], "askyesno", return_value=False):
            self.module["App"]._offer_startup_restores(app, api, "archive", ("good.jpg",))
        app.apply_restores.assert_not_called()
        with patch.object(self.module["messagebox"], "askyesno", return_value=True):
            self.module["App"]._offer_startup_restores(app, api, "archive", ("good.jpg",))
        app.apply_restores.assert_called_once_with(only_paths={"good.jpg"})


class UploadedFilesStartupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import sys
        with patch.object(sys, "excepthook"):
            cls.module = runpy.run_path(str(ROOT / "pc/photocloud_pc.pyw"))

    def test_client_opens_upload_gallery_with_preview_and_delete_action(self):
        source = (ROOT / "pc/photocloud_pc.pyw").read_text(encoding="utf-8")
        for token in ('text="Плитки с эскизами"', 'command=self._up_delete',
                      'def _up_card(', 'def _up_thumb(', 'def _up_tile_click(',
                      'self.up_tree.selection_add', 'self.thumb_pool.submit(self._up_thumb'):
            self.assertIn(token, source)

    def test_clear_upload_selection_deselects_all_and_refreshes_preview(self):
        app = SimpleNamespace(up_tree=Mock(), _up_active_id="a", _up_selection_changed=Mock())
        app.up_tree.selection.return_value = ("a", "b")
        self.module["App"]._up_clear_selection(app)
        app.up_tree.selection_remove.assert_called_once_with(("a", "b"))
        self.assertIsNone(app._up_active_id)
        app._up_selection_changed.assert_called_once_with()

    def test_startup_and_new_uploads_are_silent(self):
        api = self.module["App"]
        mock_root = Mock()
        object_under_test = SimpleNamespace(
            _up_refreshing=True, up_tree=Mock(),
            root=mock_root, upload_tab=Mock(), nb=Mock(), up_canvas=Mock(),
            upload_items=[], upload_by_id={},
            _up_active_id=None, up_thumbs={}, up_asked=set(), up_no_thumb=set(),
            up_gen=1, _up_layout=Mock(), _up_render=Mock(),
            _up_selection_changed=Mock(), up_status=Mock(), marked_uploads={}, _marked_show=Mock())
        object_under_test.up_tree.selection.return_value = ()
        object_under_test.up_tree.get_children.return_value = ()
        object_under_test.up_canvas.yview.return_value = (0.0, 1.0)
        loaded = [{"id": "0" * 32, "name": "test.jpg", "folder": "Photos",
                   "size": 100, "user": "admin"}]
        with patch.object(self.module["messagebox"], "showinfo") as shown:
            marked = dict(loaded[0], id="1" * 32, delete_at=123)
            api._up_show(object_under_test, loaded + [marked], [], "")
            self.assertEqual(object_under_test.upload_items, loaded)
            object_under_test._marked_show.assert_called_once_with([marked])
            self.assertEqual(set(object_under_test.upload_by_id), {loaded[0]["id"]})
            mock_root.after.assert_not_called()
            shown.assert_not_called()
            mock_root.bell.assert_not_called()
            api._up_show(object_under_test, loaded, [], "")
            mock_root.bell.assert_not_called()
            new_file = dict(loaded[0], id="2" * 32, name="new.jpg")
            api._up_show(object_under_test, loaded + [new_file], [], "")
            mock_root.bell.assert_not_called()
            object_under_test.nb.tab.assert_called_with(object_under_test.upload_tab, text="Загруженные (2)")
            mock_root.after.assert_not_called()
            shown.assert_not_called()

    def test_upload_move_retries_after_lost_http_response_without_duplicate(self):
        import httpx
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ident = "a"*32
            staged = f"PhotoCloud-Uploads/{ident}/photo.jpg"
            source = root/"Restored"/staged
            source.parent.mkdir(parents=True)
            data = b"original photo bytes"
            source.write_bytes(data)
            item = dict(id=ident, name="photo.jpg", staged=staged, folder="Album",
                        sha=hashlib.sha256(data).hexdigest(), size=len(data), mtime=1700000000)
            cfg = self.module["Config"]()
            cfg.root, cfg.server, cfg.client_id = directory, "https://archive.test", "agent"
            api = self.module["Api"](cfg, None)
            api.c.close()
            calls = []
            def reply(req):
                self.assertTrue(req.headers["x-pc-mac"])
                if req.url.path == "/api/pc/uploads/reserve":
                    return httpx.Response(200,json={"ok":True,"destination":json.loads(req.content)["destination"]})
                self.assertEqual(req.url.path, "/api/pc/uploads/complete")
                calls.append((json.loads(req.content), req.headers["x-pc-ctr"]))
                if len(calls) == 1:
                    raise httpx.ReadError("response lost", request=req)
                return httpx.Response(200, json={"ok":True,"already":True})
            api.c = httpx.Client(base_url=cfg.server, transport=httpx.MockTransport(reply))
            self.addCleanup(api.close)
            api.sid, api.skey, api.exp = "session", b"key", time.time()+900
            app = SimpleNamespace(cfg=cfg, api=api, busy=False,
                up_tree=Mock(), upload_by_id={ident:item}, b_up_move=Mock(),
                b_up_delete=Mock(), refresh_uploads=Mock(), up_status=Mock(),
                up_move_progress=Mock(), up_move_stop=Mock(), up_move_bar=Mock(), up_move_text=Mock(),
                bg=lambda f:f(), ui=lambda f:f())
            app.up_tree.selection.return_value = (ident,)
            cls = self.module["App"]
            with patch.object(self.module["messagebox"],"askyesno",return_value=True), \
                 patch.object(self.module["messagebox"],"showinfo"), \
                 patch.dict(os.environ,{"USERPROFILE":directory,"XDG_CONFIG_HOME":directory}):
                cls._up_move(app)
                self.assertFalse(source.exists(), "local verification must allow cleanup before ACK")
                self.assertEqual((root/"Album"/"photo.jpg").read_bytes(),data)
                self.assertEqual(calls, [])
                app.refresh_uploads.assert_called_once()
                # Run the mocked refresh's background delivery. Lose the first response.
                self.module["retry_approved_uploads"](cfg,api)
                self.assertEqual(len(calls), 1)
                self.assertEqual(calls[0][0], {"id":ident, "destination":"Album/photo.jpg"})
                self.assertEqual(len(self.module["upload_journal"](cfg)), 1)
                # Reload the client module, opening the same on-disk journal.
                restarted = runpy.run_path(str(ROOT / "pc/photocloud_pc.pyw"))
                self.assertEqual(len(restarted["upload_journal"](cfg)),1)
                restarted["retry_approved_uploads"](cfg,api)
                self.assertEqual(restarted["upload_journal"](cfg),[])
            self.assertFalse(source.exists())
            self.assertEqual([x.name for x in (root/"Album").iterdir()],["photo.jpg"])
            self.assertEqual(len(calls), 2)
            self.assertEqual(calls[0][0],calls[1][0])
            self.assertNotEqual(calls[0][1],calls[1][1])
            self.assertFalse(app.busy)

    def test_marked_uploads_use_upload_discard_not_archive_delete(self):
        cls = self.module["App"]
        item = {"id": "a" * 32, "name": "photo.jpg", "sha": "b" * 64, "size": 100, "delete_at": 123}
        app = SimpleNamespace(marked_uploads={item["id"]: item}, marked_tree=Mock(), _up_delete=Mock())
        app.marked_tree.selection.return_value = (item["id"], "stale")
        cls._marked_delete(app)
        app._up_delete.assert_called_once_with([item])

    def test_delete_requires_confirmation_before_api_call(self):
        cls = self.module["App"]
        item = {"id": "a" * 32, "name": "photo.jpg", "sha": "b" * 64, "size": 100}
        app = SimpleNamespace(up_tree=Mock(), upload_by_id={item["id"]: item},
                              busy=False, api=Mock(), bg=Mock())
        app.up_tree.selection.return_value = (item["id"],)
        with patch.object(self.module["messagebox"], "askyesno", return_value=False):
            cls._up_delete(app)
        app.api.call.assert_not_called()
        app.bg.assert_not_called()

    def test_last_clicked_tile_becomes_active_without_losing_other_selection(self):
        app_class = self.module["App"]
        first, second = "a" * 32, "b" * 32
        selected = [first]
        tree = Mock()
        tree.selection.side_effect = lambda: tuple(selected)
        tree.selection_add.side_effect = selected.append
        app = SimpleNamespace(
            _up_hit=Mock(return_value=1),
            upload_items=[{"id": first}, {"id": second}],
            up_tree=tree, _up_last_tile=0, _up_active_id=first,
            _up_selection_changed=Mock(),
        )
        app_class._up_tile_click(app, SimpleNamespace(state=0))
        self.assertEqual(selected, [first, second])
        self.assertEqual(app._up_active_id, second)
        app._up_selection_changed.assert_called_once()

    def test_preview_uses_last_clicked_not_first_selected(self):
        app_class = self.module["App"]
        first, second = "a" * 32, "b" * 32
        items = {
            first: {"id": first, "name": "top.jpg", "user": "admin", "folder": "Album"},
            second: {"id": second, "name": "last.jpg", "user": "admin", "folder": "Album"},
        }
        tree = Mock()
        tree.selection.return_value = (first, second)
        mock_views = Mock()
        mock_views.select.return_value = "gallery"
        app = SimpleNamespace(
            up_tree=tree, up_groups={}, upload_by_id=items,
            _up_active_id=second, up_views=mock_views, up_table="table",
            up_drawn={}, up_canvas=Mock(), b_up_move=Mock(), b_up_delete=Mock(),
            busy=False, up_details=Mock(), up_preview=Mock(), _up_preview_img=None,
            up_thumbs={},
        )
        with patch.object(self.module["threading"], "Thread") as new_thread:
            app_class._up_selection_changed(app)
            new_thread.return_value.start.assert_called_once()
        text = app.up_details.configure.call_args.kwargs["text"]
        self.assertIn("last.jpg", text)
        self.assertNotIn("top.jpg", text)
        self.assertIn("Выделено: 2", text)

    def test_tree_focus_selects_last_pressed_when_using_list_view(self):
        app_class = self.module["App"]
        first, second = "a" * 32, "b" * 32
        items = {k: {"id": k, "name": k + ".jpg", "user": "admin", "folder": "Album"}
                 for k in (first, second)}
        tree = Mock()
        tree.selection.return_value = (first, second)
        tree.focus.return_value = second
        mock_views = Mock()
        mock_views.select.return_value = "table"
        app = SimpleNamespace(
            up_tree=tree, up_groups={}, upload_by_id=items,
            _up_active_id=first, up_views=mock_views, up_table="table",
            up_drawn={}, up_canvas=Mock(), b_up_move=Mock(), b_up_delete=Mock(),
            busy=False, up_details=Mock(), up_preview=Mock(), _up_preview_img=None,
            up_thumbs={},
        )
        with patch.object(self.module["threading"], "Thread"):
            app_class._up_selection_changed(app, SimpleNamespace(widget=tree))
        self.assertEqual(app._up_active_id, second)

    def test_upload_destination_is_fixed_by_website_and_grouped(self):
        source = (ROOT / "pc/photocloud_pc.pyw").read_text(encoding="utf-8")
        self.assertNotIn("self.up_folder_box", source)
        self.assertNotIn("self.up_folder.get()", source)
        self.assertNotIn("def _up_new_folder(", source)
        self.assertIn('import_uploaded(root,item,item["folder"],progress=progress,', source)
        self.assertIn("self.up_groups", source)
        self.assertIn("self.up_headers", source)



class DeletionReportRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import sys
        with patch.object(sys, "excepthook"):
            cls.module = runpy.run_path(str(ROOT / "pc/photocloud_pc.pyw"))

    def setup_recovery(self, directory, n):
        import httpx
        items = [dict(path=f"{i}.jpg", size=3, mtime=1700000000,
                      at=1700000001, sha="a"*64) for i in range(n)]
        journal = [dict(it) for it in items]
        server = {it["path"]:dict(it) for it in items}
        def fetch(method, path):
            self.assertEqual((method,path),("GET","/api/pc/marks"))
            return httpx.Response(200,json={"items":list(server.values())})
        def write(entries, remove=False):
            self.assertTrue(remove)
            for entry in entries:
                journal.remove(entry)
        app = SimpleNamespace(cfg=SimpleNamespace(root=directory),
                              api=SimpleNamespace(call=Mock(side_effect=fetch)),
                              _pending_deletions=lambda:list(journal),
                              _journal=Mock(side_effect=write),
                              _show=Mock(), ui=lambda f:f())
        return app, journal, server

    def test_delete_report_is_resigned_for_a_replacement_session(self):
        import json
        import threading
        import time
        import httpx
        api = self.module["Api"].__new__(self.module["Api"])
        api.mu = threading.Lock()
        api.sid, api.exp, api.ctr, api.skey = "old", time.time() + 300, 0, b"old key"

        def session():
            api.sid, api.exp, api.ctr, api.skey = "new", time.time() + 300, 0, b"new key"

        key = Mock()
        key.sign.side_effect = lambda message: message
        api._session = session
        bodies = []

        def request(method, path, *, content, headers, timeout):
            body = json.loads(content)
            message = self.module["delete_message"](headers["x-pc-sid"], body["ts"], body["items"])
            self.assertEqual(self.module["b64d"](body["sig"]), message)
            bodies.append(headers["x-pc-sid"])
            return httpx.Response(401 if len(bodies) == 1 else 200, json={"count": 1})

        api.c = SimpleNamespace(request=request)
        app = SimpleNamespace(api=api, key=key)
        item = dict(path="sample.jpg", size=3, mtime=1700000000, at=1700000001, sha="a"*64)
        self.assertEqual(self.module["App"]._report(app, [item]), 1)
        self.assertEqual(bodies, ["old", "new"])

    def test_recovery_reports_50_at_a_time(self):
        with tempfile.TemporaryDirectory() as directory:
            app,journal,server = self.setup_recovery(directory,121)
            def report(batch):
                for it in batch:
                    server.pop(it["path"])
                return len(batch)
            app._report = Mock(side_effect=report)
            self.module["App"]._load(app)
            self.assertEqual([len(c.args[0]) for c in app._report.call_args_list],[50,50,21])
            self.assertEqual(journal,[])
            app._show.assert_called_once_with([])
            self.assertEqual(app.api.call.call_count,1)

    def test_partial_confirmation_clears_only_known_entries(self):
        with tempfile.TemporaryDirectory() as directory:
            app,journal,server = self.setup_recovery(directory,3)
            def report(batch):
                server.pop(batch[0]["path"])
                server.pop(batch[2]["path"])
                return 2
            app._report = Mock(side_effect=report)
            self.module["App"]._load(app)
            self.assertEqual([i["path"] for i in journal],["1.jpg"])
            self.assertEqual([i["path"] for i in app._show.call_args.args[0]],["1.jpg"])
            self.assertEqual(app.api.call.call_count,2)

    def test_lost_ack_keeps_unconfirmed_and_stops_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            app,journal,server = self.setup_recovery(directory,121)
            def report(batch):
                for it in batch[:5]:
                    server.pop(it["path"])
                raise ConnectionError("lost response")
            app._report = Mock(side_effect=report)
            self.module["App"]._load(app)
            self.assertEqual(app._report.call_count,1)
            self.assertEqual(len(journal),116)
            self.assertEqual(len(app._show.call_args.args[0]),116)

    def test_connection_stays_down_preserves_entire_journal(self):
        import httpx
        with tempfile.TemporaryDirectory() as directory:
            app,journal,server = self.setup_recovery(directory,60)
            app.api.call.side_effect = [
                httpx.Response(200,json={"items":list(server.values())}),
                ConnectionError("offline")]
            app._report = Mock(side_effect=ConnectionError("offline"))
            self.module["App"]._load(app)
            self.assertEqual(app._report.call_count,1)
            self.assertEqual(len(journal),60)
            self.assertEqual(len(app._show.call_args.args[0]),60)
