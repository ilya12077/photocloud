"""Проверки прямой записи на ПК без сохранения медиа на сервере."""
import ast
import hashlib
import os
import re
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from app.uploads import UploadQueue, destination_folder, media_name, import_path, UPLOAD_PREFIX, duplicate_status
from app.storage import LocalStorage
from test_offline import production_function

ROOT = Path(__file__).resolve().parents[1]


class DirectUploadTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.pc = self.root / "pc"  # имитирует файл. систему именно ПК
        self.pc.mkdir()
        self.server = self.root / "server"
        self.server.mkdir()
        self.writer = SimpleNamespace(local=True, enabled=True, storage=SimpleNamespace(root=self.pc))
        self.queue = UploadQueue(self.writer)

    def upload(self, name="photo.jpg", content=b"photo-bytes", folder="Google Фото/2026"):
        started = self.queue.start("admin", name, folder, len(content), 1700000000)
        ident = started["id"]
        split = max(1,len(content)//2)
        self.assertEqual(self.queue.chunk(ident, "admin", 0, content[:split]), split)
        self.assertEqual(self.queue.chunk(ident, "admin", split, content[split:]), len(content))
        return ident, self.queue.finish(ident, "admin")

    def test_upload_preview_survives_database_reopen_and_index_pruning(self):
        from app.db import DB
        from app.library import Photo
        db = DB(self.server / "preview.db")
        ident, sha, data = "a" * 32, "b" * 64, b"thumbnail"
        db.run("INSERT INTO upload_previews(id,sha,kind,data) VALUES(?,?,?,?)", (ident, sha, "webp:400:60", data))
        db.run("INSERT INTO upload_imports VALUES(?,?,?,?,?,?)",
               (ident, sha, "album/new.jpg", 123, 1700000000, 1700000001))
        db.vthumbs_prune(set())
        db.con.close()
        db = DB(self.server / "preview.db")
        try:
            self.assertEqual(db.run("SELECT data FROM upload_previews WHERE id=?", (ident,)), [(data,)])
            self.assertEqual(db.run("SELECT destination FROM upload_imports WHERE id=?", (ident,)),
                             [("album/new.jpg",)])
            p = Photo("abc", "album/new.jpg", 0, "new.jpg", 123, 1700000000, ".jpg")
            self.assertEqual(p.cache_key(), "album/new.jpg\0" + "123\0" + "1700000000")
        finally:
            db.con.close()

    def test_background_scan_yields_to_chunk_without_publishing_partial_list(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch

        for i in range(6):
            self.upload(f"{i}.jpg")
        active = self.queue.start("admin", "video.mp4", "", 4, 1700000000)
        self.queue._foreground_at = 0
        received = self.queue.received.copy()
        reading, waiting = threading.Event(), threading.Event()
        read, signal = self.queue._read_manifest, self.queue.defer_scan

        def slow_read(ident):
            reading.set()
            self.assertTrue(waiting.wait(5))
            return read(ident)

        def writer_waiting():
            signal()
            waiting.set()

        with patch.object(self.queue, "_read_manifest", side_effect=slow_read) as probe, \
                patch.object(self.queue, "defer_scan", side_effect=writer_waiting), \
                ThreadPoolExecutor(2) as pool:
            scan = pool.submit(self.queue.verified_list, interruptible=True)
            self.assertTrue(reading.wait(5))
            self.assertEqual(self.queue.chunk(active["id"], "admin", 0, b"data"), 4)
            self.assertIsNone(scan.result(5))
            self.assertEqual(probe.call_count, 1)
        self.assertEqual(self.queue.received, received)
        self.queue.finish(active["id"], "admin")
        self.assertEqual(len(self.queue.verified_list()), 7)

    def test_upload_can_write_while_previous_file_is_verifying(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch

        first = self.queue.start("admin", "large.mp4", "", 4, 1700000000)["id"]
        self.queue.chunk(first, "admin", 0, b"data")
        reading, release = threading.Event(), threading.Event()
        original = self.queue._verify_read

        def pause(item, source):
            reading.set()
            if not release.wait(5):
                raise TimeoutError("test verification blocked")
            return original(item, source)

        with patch.object(self.queue, "_verify_read", side_effect=pause), ThreadPoolExecutor(2) as pool:
            verifying = pool.submit(self.queue.finish, first, "admin")
            try:
                self.assertTrue(reading.wait(2))
                self.assertIsNone(self.queue.get(first))
                second = pool.submit(self.queue.start, "admin", "next.jpg", "", 3, 1700000000).result(2)["id"]
                self.assertEqual(pool.submit(self.queue.chunk, second, "admin", 0, b"abc").result(2), 3)
                self.assertFalse(verifying.done())
            finally:
                release.set()
            self.assertEqual(verifying.result(5)["sha"], hashlib.sha256(b"data").hexdigest())
            self.assertEqual(self.queue.finish(second, "admin")["state"], "ready")

    def test_corrupted_pc_copy_is_not_published(self):
        ident = self.queue.start("admin", "corrupt.mp4", "", 4, 1700000000)["id"]
        self.queue.chunk(ident, "admin", 0, b"data")
        part = self.pc / "Restored" / UPLOAD_PREFIX / ident / "corrupt.mp4.photocloud-part"
        part.write_bytes(b"oops")
        with self.assertRaisesRegex(OSError, "SHA-256"):
            self.queue.finish(ident, "admin")
        self.assertNotIn(ident, self.queue.active)
        self.assertIsNone(self.queue.get(ident))
        self.assertFalse(part.exists())

    def test_cancel_during_verification_never_publishes_manifest(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import patch

        ident = self.queue.start("admin", "cancel.mp4", "", 4, 1700000000)["id"]
        self.queue.chunk(ident, "admin", 0, b"data")
        reading, release = threading.Event(), threading.Event()
        original = self.queue._verify_read
        def pause(item, source):
            reading.set()
            if not release.wait(5):
                raise TimeoutError("test verification blocked")
            return original(item, source)
        with patch.object(self.queue, "_verify_read", side_effect=pause), ThreadPoolExecutor(1) as pool:
            verifying = pool.submit(self.queue.finish, ident, "admin")
            try:
                self.assertTrue(reading.wait(2))
                self.assertFalse(self.queue.cancel(ident, "other"))
                self.assertTrue(self.queue.cancel(ident, "admin"))
            finally:
                release.set()
            with self.assertRaises(ValueError):
                verifying.result(5)
        self.assertNotIn(ident, self.queue.active)
        self.assertIsNone(self.queue.get(ident))
        self.assertFalse((self.pc / "Restored" / UPLOAD_PREFIX / ident / "cancel.mp4").exists())

    def test_uploaded_video_is_seekable_at_end(self):
        content = b"start" + b"x" * (5 * 1024 * 1024) + b"moov-at-end"
        ident, item = self.upload("clip.mp4", content)
        received, source = self.queue.open_received(ident)
        with source:
            self.assertEqual(source.seek(-11, 2), len(content) - 11)
            self.assertEqual(source.read(), b"moov-at-end")
        self.assertEqual(received["sha"], hashlib.sha256(content).hexdigest())
        self.assertEqual(list(self.server.iterdir()), [])

    def test_supported_and_unsafe_paths(self):
        for name in ("a.JPG", "video.MP4", "scan.heic", "raw.DNG", "movie.avi", "movie.mts"):
            self.assertEqual(media_name(name), name)
        for name in ("test.exe","../foo.jpg","CON.mp4","bad:name.mov","x/abc.jpg"):
            with self.subTest(name=name), self.assertRaises(ValueError):
                media_name(name)
        self.assertEqual(import_path("Google Фото/2026", "a.jpg"), "Google Фото/2026/a.jpg")
        for folder in ("../bad","Restored",".photocloud/uploads","A//B","C:\\Windows"):
            with self.subTest(folder=folder), self.assertRaises(ValueError):
                destination_folder(folder)

    def test_blocks_go_straight_to_pc_and_not_to_server_disk(self):
        content = b"abcdef" * 1000
        started = self.queue.start("admin","large.mp4","Альбом",len(content),1700000000)
        ident = started["id"]
        pc_part = self.pc / "Restored" / UPLOAD_PREFIX / ident / "large.mp4.photocloud-part"
        self.assertTrue(pc_part.exists())
        self.assertEqual(list(self.server.iterdir()), [])
        self.queue.chunk(ident,"admin",0,content[:1000])
        self.assertEqual(pc_part.read_bytes(),content[:1000])
        self.queue.chunk(ident,"admin",1000,content[1000:])
        done = self.queue.finish(ident,"admin")
        self.assertEqual(done["state"],"ready")
        self.assertEqual(done["sha"],hashlib.sha256(content).hexdigest())
        self.assertFalse(pc_part.exists())
        self.assertEqual((pc_part.parent / "large.mp4").read_bytes(),content)
        self.assertTrue((pc_part.parent / "manifest.json").exists())
        self.assertEqual(list(self.server.iterdir()), [])
        self.assertEqual(b"".join(self.queue.iter_media(ident)),content)

    def test_restart_reads_only_manifest_on_pc(self):
        ident, item = self.upload("photo.jpg", b"photo content")
        restarted = UploadQueue(self.writer)
        self.assertEqual(len(restarted.list()), 1)
        self.assertEqual(restarted.get(ident)["staged"], item["staged"])
        self.assertTrue(restarted.completed(ident, "Альбом/photo.jpg"))
        self.assertEqual(restarted.list(), [])
        self.assertFalse((self.pc / "Restored" / UPLOAD_PREFIX / ident / "manifest.json").exists())

    def test_discard_received_upload_removes_only_restored_copy(self):
        ident, item = self.upload("web.jpg", b"uploaded photo", "Album")
        original = self.pc / "Album" / "web.jpg"
        original.parent.mkdir()
        original.write_bytes(b"KEEP ORIGINAL")
        folder = self.pc / "Restored" / UPLOAD_PREFIX / ident
        self.assertTrue((folder / "manifest.json").exists())
        self.assertTrue(self.queue.discard(ident, item["sha"]))
        self.assertFalse((folder / "web.jpg").exists())
        self.assertFalse((folder / "manifest.json").exists())
        self.assertEqual(original.read_bytes(), b"KEEP ORIGINAL")
        self.assertEqual(self.queue.list(), [])

    def test_discard_retries_only_temporary_sharing_violation(self):
        from unittest.mock import patch
        ident, item = self.upload("web.jpg", b"uploaded photo")
        real_remove = self.queue._remove
        attempted = []
        def remove(path):
            if Path(path).name == "web.jpg":
                attempted.append(path)
                if len(attempted) < 3:
                    error = OSError("sharing violation")
                    error.ntstatus = 0xC0000043
                    raise error
            return real_remove(path)
        with patch.object(self.queue, "_remove", side_effect=remove), patch("app.uploads.time.sleep"):
            self.assertTrue(self.queue.discard(ident, item["sha"]))
        self.assertEqual(len(attempted), 3)
        self.assertIsNone(self.queue.get(ident))

    def test_discard_does_not_retry_access_denied(self):
        from unittest.mock import patch
        ident, item = self.upload("web.jpg", b"uploaded photo")
        error = PermissionError("access denied")
        error.ntstatus = 0xC0000022
        with patch.object(self.queue, "_remove", side_effect=error) as remove:
            with self.assertRaises(PermissionError):
                self.queue.discard(ident, item["sha"])
            self.assertEqual(remove.call_count, 1)
        self.assertIsNotNone(self.queue.get(ident))

    def test_discard_refuses_wrong_sha(self):
        ident, item = self.upload("web.jpg", b"uploaded photo")
        with self.assertRaises(ValueError):
            self.queue.discard(ident, "0" * 64)
        self.assertIsNotNone(self.queue.get(ident))
        self.assertTrue((self.pc / "Restored" / UPLOAD_PREFIX / ident / "web.jpg").exists())

    def test_discard_refuses_modified_size_or_symlink(self):
        ident, item = self.upload("photo.jpg", b"original content")
        path = self.pc / "Restored" / UPLOAD_PREFIX / ident / "photo.jpg"
        path.write_bytes(b"changed length")
        with self.assertRaises(ValueError):
            self.queue.discard(ident, item["sha"])
        self.assertTrue(path.exists())
        path.unlink()
        external = self.pc / "gallery_original.jpg"
        external.write_bytes(b"outside")
        try:
            path.symlink_to(external)
        except (OSError, NotImplementedError):
            self.skipTest("Symlinks not allowed on this machine")
        with self.assertRaises(ValueError):
            self.queue.discard(ident, item["sha"])
        self.assertEqual(external.read_bytes(), b"outside")

    def test_pc_discard_endpoint_rejects_unsigned_users(self):
        source = (ROOT / "app/main.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        fn = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)
                  and n.name == "pc_upload_discard")
        self.assertIn("Depends(require_pc)", ast.get_source_segment(source, fn))
        self.assertIn("upload_queue.discard", ast.get_source_segment(source, fn))

    def test_smb_adapts_to_repeated_credit_pressure_and_recovers_in_steps(self):
        from app import storage
        from unittest.mock import patch
        gate = storage._Gate(6, 4)
        with patch.object(storage.time, "monotonic", return_value=100) as now:
            self.assertEqual(gate.credit_shortage(), 2)
            self.assertEqual(gate.block_size(), 65536)
            self.assertEqual(gate.credit_shortage(), 1)
            self.assertTrue(gate.acquire(False, 0))
            self.assertFalse(gate.acquire(True, 0))
            gate.release(False)
            for _ in range(10):
                gate.success()
            self.assertEqual(gate.limit, 1)
            now.return_value += 300
            gate.success()
            self.assertEqual(gate.limit, 2)
            for cap in range(3, 7):
                now.return_value += 15
                for _ in range(8):
                    gate.success()
                self.assertEqual(gate.limit, cap)
            self.assertEqual(gate.block_size(), 262144)

    def test_smb_short_write_and_rejected_request_resume_at_confirmed_offset(self):
        from app import storage
        from unittest.mock import patch, Mock
        from smbprotocol.exceptions import SMBException
        busy = SMBException("Request requires 4 credits but only 1 credits are available")
        stream = Mock()
        data = b"head" + os.urandom(135000)
        received = bytearray()
        sizes = []
        def write(buf):
            sizes.append(len(buf))
            if len(sizes) == 1:
                buf = buf[:4]
            elif len(sizes) == 2:
                raise busy
            elif len(sizes) == 3:
                return 0
            received.extend(buf)
            return len(buf)
        stream.write.side_effect = write
        stream.tell.side_effect = lambda: 1024 + len(received)
        stream.flush.side_effect = [busy, None]
        gate = storage._Gate(6, 4)
        with patch.object(storage, "_gate", gate), patch.object(storage.time, "sleep"), \
                self.assertLogs("photocloud.storage", level="WARNING") as messages:
            self.assertEqual(storage._write_smb_block(stream, data, 1024), len(data))
        self.assertEqual(received, data)
        self.assertEqual(sizes[2], 65536)
        self.assertEqual(stream.flush.call_count, 2)
        self.assertEqual(gate.used, 0)
        self.assertIn("операция=запись загрузки", messages.output[0])
        self.assertIn("сброс буфера загрузки", messages.output[-1])

    def test_smb_never_replays_unknown_or_advanced_write(self):
        from app import storage
        from unittest.mock import patch, Mock
        from smbprotocol.exceptions import SMBException
        for error in (TimeoutError(), SMBException("Request requires 1 credits but only 0 credits are available")):
            stream = Mock()
            stream.write.side_effect = error
            stream.tell.return_value = 2
            with patch.object(storage, "_gate", storage._Gate(6, 4)):
                with self.assertRaises(type(error)):
                    storage._write_smb_block(stream, b"data", 0)
            stream.write.assert_called_once_with(b"data")
            stream.flush.assert_not_called()

    def test_smb_upload_retries_start_but_does_not_replay_failed_write(self):
        from unittest.mock import Mock, patch
        from app import storage
        from test_offline import SMBNoCredits

        writer = storage.RestoreWriter.__new__(storage.RestoreWriter)
        writer.local, writer.enabled = False, True
        writer.root = r"\\host\Restored"
        writer.host, writer._kw = "host", {}
        writer._smb = Mock()
        stream = writer._smb.open_file.return_value
        writer._smb.mkdir.side_effect = [SMBNoCredits(), None, None, None]
        writer._smb.open_file.side_effect = [SMBNoCredits(), stream]
        stream.write.side_effect = SMBNoCredits()
        writer._smb.remove.side_effect = RuntimeError("cleanup failed")
        queue = UploadQueue(writer)
        with patch.object(storage, "_gate", storage._Gate(6, 4)), patch.object(storage.time, "sleep"):
            item = queue.start("admin", "photo.jpg", "", 4, 1700000000)
            self.assertEqual(writer._smb.mkdir.call_count, 4)
            self.assertEqual(writer._smb.open_file.call_count, 2)
            with self.assertRaises(SMBNoCredits):
                queue.chunk(item["id"], "admin", 0, b"data")
            stream.write.assert_called_once_with(b"data")
            self.assertFalse(queue.active)

    def test_offline_writer_rejects_upload_before_bytes(self):
        self.writer.enabled = False
        with self.assertRaises(ConnectionError):
            self.queue.start("admin","new.mp4","",100,1700000000)
        self.assertEqual(self.queue.active,{})
        self.assertEqual(list(self.server.iterdir()),[])

    def test_wrong_offsets_and_other_users_rejected(self):
        task = self.queue.start("admin", "a.jpg", "", 5, 1700000000)
        ident = task["id"]
        with self.assertRaises(ValueError):
            self.queue.chunk(ident,"other",0,b"hello")
        with self.assertRaises(ValueError):
            self.queue.chunk(ident,"admin",4,b"e")
        self.queue.chunk(ident,"admin",0,b"hello")
        with self.assertRaises(ValueError):
            self.queue.chunk(ident,"admin",0,b"x")
        self.assertEqual(self.queue.finish(ident,"admin")["state"],"ready")

    def test_cancel_removes_partial_upload_on_pc(self):
        started = self.queue.start("admin","cancel.mp4","",10,1700000000)
        ident = started["id"]
        self.queue.chunk(ident,"admin",0,b"abc")
        self.assertFalse(self.queue.cancel(ident,"intruder"))
        self.assertTrue(self.queue.cancel(ident,"admin"))
        base = self.pc / "Restored" / UPLOAD_PREFIX / ident
        self.assertFalse((base / "cancel.mp4.photocloud-part").exists())
        self.assertFalse((base / "manifest.json").exists())


    def test_duplicate_classification_compares_same_name_by_size(self):
        self.assertEqual(duplicate_status(2048, None), "new")
        self.assertEqual(duplicate_status(2048, 4096), "duplicate")
        self.assertEqual(duplicate_status(4096, 4096), "duplicate")
        self.assertEqual(duplicate_status(8192, 4096), "larger")

    def test_duplicate_metadata_check_does_not_read_media(self):
        folder = self.pc / "Album"
        folder.mkdir()
        file = folder / "photo.jpg"
        file.write_bytes(b"a" * 100)
        storage = LocalStorage(str(self.pc))
        self.assertEqual(storage.file_size("Album/photo.jpg"), 100)
        self.assertIsNone(storage.file_size("Album/missing.jpg"))
        with self.assertRaises(ValueError):
            storage.file_size("../secrets.jpg")

    def test_duplicate_check_retries_catalogue_reads_and_keeps_last_complete_list(self):
        from unittest.mock import Mock, patch
        from smbprotocol.exceptions import SMBException

        busy = SMBException("Request requires 1 credits but only 0 credits are available")
        smb = Mock()
        queue = UploadQueue(SimpleNamespace(local=False, root="root", _smb=smb, _kw={}, reconnect_uploads=Mock(return_value=False)))
        ident = "a" * 32
        item = {"id": ident, "state": "ready", "name": "photo.jpg", "size": 20,
                "folder": "", "created": 1}
        with patch("app.storage.SMB_CREDIT_RETRIES", 2), patch("app.storage.time.sleep"), \
                patch.object(queue, "_read_manifest", return_value=item):
            smb.listdir.side_effect = [busy, [ident]]
            self.assertEqual(queue.pending_sizes(), {("", "photo.jpg"): 20})
            self.assertEqual(smb.listdir.call_count, 2)
            queue.last_refresh = 0
            smb.listdir.side_effect = busy
            for read in (queue.pending_sizes, queue.verified_list):
                with self.assertRaises(ConnectionError):
                    read()
                self.assertEqual(queue.received, {ident: item})
                self.assertEqual(queue.last_refresh, 0)
            queue.writer.reconnect_uploads.return_value = True
            smb.listdir.side_effect = [busy, busy, [ident]]
            self.assertEqual(queue.pending_sizes(), {("", "photo.jpg"): 20})

    def test_already_received_and_active_uploads_count_as_duplicates(self):
        self.upload("Same.JPG", b"a" * 10, "Album")
        active = self.queue.start("admin", "same.jpg", "ALBUM", 30, 1700000000)
        pending = self.queue.pending_sizes()
        self.assertEqual(pending[("album", "same.jpg")], 30)
        self.queue.cancel(active["id"], "admin")
        self.assertEqual(self.queue.pending_sizes()[("album", "same.jpg")], 10)

    def test_duplicate_preflight_is_admin_only_and_rechecked_at_start(self):
        src = (ROOT / "app/main.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        check_fn = next(x for x in tree.body if isinstance(x, ast.AsyncFunctionDef)
                        and x.name == "upload_check")
        start_fn = next(x for x in tree.body if isinstance(x, ast.AsyncFunctionDef)
                        and x.name == "upload_start")
        check_source = ast.get_source_segment(src, check_fn)
        start_source = ast.get_source_segment(src, start_fn)
        self.assertIn("Depends(require_admin)", check_source)
        self.assertIn("PC.is_up()", check_source)
        self.assertIn("storage.file_size(", src)
        self.assertIn("pending_sizes()", src)
        self.assertIn('decision["status"] == "duplicate"', start_source)
        self.assertIn('decision["status"] == "larger"', start_source)
        self.assertIn("allow_larger", start_source)

    def test_completed_upload_shows_result_not_stuck_at_100_percent(self):
        js = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        self.assertIn('id="up-result"', html)
        self.assertIn('id="up-result-title"', html)
        self.assertIn("function upShowResult(", js)
        self.assertIn("$('up-progress-wrap').hidden = true", js)
        self.assertIn("'Загрузка завершена'", js)
        self.assertIn("upShowResult(UP.done, skips.length, errors, ctrl.signal.aborted)", js)
        self.assertIn("Проверка SHA-256 на ПК", js)
        self.assertIn("upResetResult();", js)

    def test_latest_indexed_photo_sets_default_destination(self):
        from app.library import Library
        fake = SimpleNamespace(_feed=[
            SimpleNamespace(video=True, rel="Videos/newest.mp4"),
            SimpleNamespace(video=False, rel="Album/2026/newest.jpg"),
            SimpleNamespace(video=False, rel="Album/2025/old.jpg"),
        ])
        self.assertEqual(Library.latest_photo_folder(fake), "Album/2026")
        self.assertEqual(Library.latest_photo_folder(SimpleNamespace(_feed=[])), "")
        source = (ROOT / "app/main.py").read_text(encoding="utf-8")
        self.assertIn('"default_folder": library.latest_photo_folder()', source)
        js = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        self.assertIn("data.default_folder", js)
        self.assertIn("UP.folderEdited", js)

    def test_progress_shows_sent_remaining_speed_and_eta_for_entire_batch(self):
        js = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        self.assertIn('id="up-progress-stats"', html)
        for fragment in ("function upProgressTracker(", "Передано ", " · осталось ",
                         " · скорость ", " · время до конца ", "tracker.skip(f.size)",
                         "tracker.complete(f.size)", "tracker.render(uploadedBytes",
                         "onVerify()"):
            self.assertIn(fragment, js)

    def test_excessive_server_ui_descriptions_are_removed(self):
        html = (ROOT / "app/static/admin.html").read_text(encoding="utf-8")
        main_html = (ROOT / "app/static/index.html").read_text(encoding="utf-8")
        js = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
        self.assertNotIn("Только администратор. Передача возможна только при включённом ПК.", main_html)
        self.assertNotIn("Файлы уже сохранены в Restored на ПК. Для переноса", js)
        self.assertNotIn("Уже записан в Restored · ожидает переноса клиентом ПК", js)
        self.assertNotIn("Клиент бэкапа на другом компьютере копирует оригиналы", html)
        self.assertNotIn("Хеши файлов</b> считаются сами", html)
        self.assertNotIn("Программа <b>photocloud_pc.pyw</b>", html)

    def test_server_endpoints_require_admin_and_online_pc(self):
        src = (ROOT / "app/main.py").read_text(encoding="utf-8")
        t = ast.parse(src)
        for name in ("upload_folders","upload_list","upload_check","upload_start","upload_chunk",
                     "upload_finish","upload_cancel","upload_media","upload_thumb"):
            f = next(n for n in t.body if isinstance(n,ast.AsyncFunctionDef) and n.name==name)
            text = ast.get_source_segment(src,f)
            self.assertIn("require_admin",text.splitlines()[0]+"\n"+"\n".join(text.splitlines()[:5]))
        for name in ("upload_start","upload_chunk","upload_finish"):
            f = next(n for n in t.body if isinstance(n,ast.AsyncFunctionDef) and n.name==name)
            self.assertIn("PC.is_up()",ast.get_source_segment(src,f))
        self.assertNotIn("incoming-uploads",src)
        self.assertNotIn("_upload_stage_loop",src)


class PCUploadImportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.safe_rel = production_function("pc/photocloud_pc.pyw", "safe_rel")
        self.restore_path = production_function("pc/photocloud_pc.pyw", "restore_path",
                                                 globals_={"safe_rel": self.safe_rel, "os": os, "re": re})
        self.restore_digest = production_function("pc/photocloud_pc.pyw", "restore_digest",
                                                   globals_={"hashlib": hashlib})
        self.move = production_function("pc/photocloud_pc.pyw", "import_uploaded",
                                        globals_={"safe_rel":self.safe_rel,
                                                  "restore_path":self.restore_path,
                                                  "restore_digest":self.restore_digest,
                                                  "os":os, "re":re, "hashlib":hashlib, "Path":Path})

    def item(self, payload=b"real photo bytes", name="first.jpg"):
        import uuid
        ident = uuid.uuid4().hex
        staged = f"PhotoCloud-Uploads/{ident}/{name}"
        src = self.root / "Restored" / "PhotoCloud-Uploads" / ident / name
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(payload)
        return {"id":ident, "name":name, "staged":staged,
                "sha":hashlib.sha256(payload).hexdigest(), "size":len(payload),
                "mtime":1700000000, "folder":"Google Фото/2026"}

    def test_import_creates_new_folder_without_touching_restored_before_ack(self):
        item = self.item()
        dst = self.move(self.root, item, "Google Фото/2026/Новая папка")
        self.assertEqual(dst, "Google Фото/2026/Новая папка/first.jpg")
        self.assertEqual((self.root / Path(dst)).read_bytes(), b"real photo bytes")
        self.assertTrue((self.root / "Restored" / Path(item["staged"])).exists())
        self.assertEqual(self.move(self.root, item, "Google Фото/2026/Новая папка"), dst)

    def test_collision_does_not_replace_another_file(self):
        existing = self.root / "Album" / "first.jpg"
        existing.parent.mkdir()
        existing.write_bytes(b"important original")
        item = self.item(payload=b"new photo")
        dst = self.move(self.root, item, "Album")
        self.assertEqual(dst, "Album/first (2).jpg")
        self.assertEqual(existing.read_bytes(), b"important original")
        self.assertEqual((self.root / "Album/first (2).jpg").read_bytes(), b"new photo")

    def transfer_client(self):
        import json
        import logging
        import sqlite3
        import threading
        from contextlib import closing
        path = ROOT / "pc/photocloud_pc.pyw"
        names = {"safe_rel", "restore_path", "restore_digest", "import_uploaded",
                 "upload_journal", "upload_stamp", "prepare_upload", "finish_upload",
                 "upload_batches", "move_upload_batch", "retry_approved_uploads"}
        tree = ast.parse(path.read_text(encoding="utf-8"))
        tree.body = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names]
        scope = dict(globals(), json=json, sqlite3=sqlite3, closing=closing,
                     app_dir=lambda: self.root, _upload_move_lock=threading.RLock(),
                     log=logging.getLogger("test.transfer"), ServerError=RuntimeError)
        exec(compile(tree, str(path), "exec"), scope)
        cfg = SimpleNamespace(root=str(self.root), server="test", client_id="pc")
        return cfg, scope

    def test_readback_detects_bad_write_before_publication(self):
        item = self.item()
        def damage(n):
            if n == 0:
                tmp = next((self.root / "Photos").glob(".photocloud-upload-*.tmp"))
                tmp.write_bytes(b"x" * item["size"])
                os.utime(tmp, (item["mtime"], item["mtime"]))
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            self.move(self.root, item, "Photos", verify_progress=damage)
        self.assertEqual(list((self.root / "Photos").iterdir()), [])
        self.assertTrue((self.root / "Restored" / item["staged"]).exists())

    def test_cleanup_precedes_server_report_and_retry_never_recopies(self):
        cfg, client = self.transfer_client()
        item = self.item()
        src = self.root / "Restored" / item["staged"]
        dst = self.root / item["folder"] / item["name"]
        calls = []
        def call(method, path, body):
            calls.append(path.split("/")[-1])
            if path.endswith("/complete"):
                self.assertFalse(src.exists())
                if calls.count("complete") == 1:
                    raise OSError("offline")
            return SimpleNamespace(status_code=200, json=lambda: dict(body, ok=True))
        api = SimpleNamespace(call=call)
        self.assertEqual(client["move_upload_batch"](cfg, api, [item], defer_report=True), ([item], []))
        self.assertFalse(src.exists())
        self.assertEqual(dst.read_bytes(), b"real photo bytes")
        self.assertEqual(calls, ["reserve"])
        client["restore_digest"] = lambda *a: self.fail("unexpected rehash")
        with self.assertLogs("test.transfer", level="WARNING"):
            client["retry_approved_uploads"](cfg, api)
        self.assertEqual(len(client["upload_journal"](cfg)), 1)
        client["retry_approved_uploads"](cfg, api)
        self.assertEqual(client["upload_journal"](cfg), [])
        self.assertEqual(calls, ["reserve", "complete", "complete"])
        self.assertEqual(list(dst.parent.iterdir()), [dst])

    def test_changed_destination_prevents_local_cleanup(self):
        cfg, client = self.transfer_client()
        item = self.item()
        api = SimpleNamespace(call=lambda method, path, body:
                              SimpleNamespace(status_code=200, json=lambda: dict(body, ok=True)))
        record = client["prepare_upload"](cfg, item, api=api)
        (self.root / record[1]).write_bytes(b"changed")
        with self.assertRaises(ValueError):
            client["finish_upload"](cfg, record)
        self.assertTrue((self.root / "Restored" / item["staged"]).exists())

    def test_index_flags_corruption_after_local_cleanup(self):
        import logging
        import threading
        import time
        from app.db import DB
        from app.pending import PendingCatalogue
        from app.library import Photo
        db = DB(self.root / "test.db")
        self.addCleanup(db.con.close)
        db.run("CREATE TABLE archive_events(id TEXT PRIMARY KEY, at REAL, kind TEXT, src TEXT, dst TEXT, received REAL)")
        pending = PendingCatalogue(db)
        item = dict(self.item(), state="ready")
        rel = item["folder"] + "/" + item["name"]
        pending.remember([item])
        pending.reserve(item["id"], item["sha"], rel)
        pending.commit_verified(item["id"], item["sha"], rel, item["size"], item["mtime"])
        dst = self.root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(b"x" * item["size"])
        os.utime(dst, (item["mtime"], item["mtime"]))
        photo = Photo("abc", rel, 0, item["name"], item["size"], item["mtime"], ".jpg")
        def ignore(*args):
            pass
        scope = dict(db=db, pending_catalogue=pending, storage=LocalStorage(str(self.root)),
                     time=time, hashlib=hashlib, log=logging.getLogger("test.index"),
                     mine=SimpleNamespace(mu=threading.Lock(), reload=ignore),
                     _dmg_mu=threading.Lock(), restorer=SimpleNamespace(enabled=True),
                     _nosource_set=ignore, _bump_list=ignore, audit=ignore, _notify=ignore,
                     RESTORED="Restored", clean=lambda s, n: s)
        for name in ("_damaged_found", "_hash_mismatch", "_finish_upload_imports"):
            scope[name] = production_function("app/main.py", name, globals_=scope)
        with self.assertLogs("test.index", level="WARNING"):
            scope["_finish_upload_imports"]([photo])
        self.assertEqual(db.damaged_get(rel)["state"], "found")
        self.assertEqual(db.hashes_load()[photo.cache_key()], item["sha"])

    def test_pc_preserves_dng_original(self):
        item = self.item(payload=b"II*\x00camera data", name="camera.DNG")
        dst = self.move(self.root, item, "Photos")
        self.assertEqual((self.root / dst).read_bytes(), b"II*\x00camera data")

    def test_wrong_sha_prevents_copy(self):
        item = self.item()
        item["sha"] = "0" * 64
        with self.assertRaises(ValueError):
            self.move(self.root, item, "Photos")
        self.assertFalse((self.root / "Photos/first.jpg").exists())

    def test_executable_and_mismatched_names_rejected_on_pc(self):
        for name in ("run.exe", "launch.cmd", "run.ps1", "CON.jpg"):
            item = self.item(name=name)
            with self.assertRaises(ValueError):
                self.move(self.root, item, "Photos")
        item = self.item()
        item["name"] = "different.jpg"
        with self.assertRaises(ValueError):
            self.move(self.root, item, "Photos")

    def test_path_traversal_prevents_copy(self):
        item = self.item()
        with self.assertRaises(ValueError):
            self.move(self.root, item, "../outside")


if __name__ == "__main__":
    unittest.main()
