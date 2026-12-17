import ast, io, hashlib, unittest
from unittest.mock import MagicMock
from types import SimpleNamespace
from pathlib import Path

source = ast.parse((Path(__file__).resolve().parents[1] / "app/main.py").read_text(encoding="utf-8"))
def extract(node, name, env):
    fn = next(n for n in ast.walk(node) if isinstance(n, ast.FunctionDef) and n.name == name)
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "main.py", "exec"), env)
    return env[name]

class UploadVerification(unittest.TestCase):
    def setUp(self):
        self.sha = hashlib.sha256(b"abc").hexdigest()
        self.path = "a.jpg"
        self.env = env = {k: MagicMock() for k in (
            "storage pending_catalogue upload_queue mine log db library _hash_mismatch "
            "_promote_upload_details _promote_upload_preview").split()}
        env.update(hashlib=hashlib, ident="id", destination=self.path, item=dict(size=3,sha=self.sha))
        self.storage = env["storage"]
        self.storage.file_stamp.return_value = (3, 42)
        self.storage.open.side_effect = lambda path: io.BytesIO(b"abc")
        self.catalogue = env["pending_catalogue"]
        self.catalogue.reserved_paths.return_value = {self.path:True}
        env["upload_queue"].get.return_value = env["item"]
        env["db"].run.return_value = [("id", self.sha, self.path, 3, 42, 0)]
        self.photo = SimpleNamespace(size=3, mtime=42, rel=self.path, cache_key=lambda:"key", taken=0)
        self.scan = extract(source, "_finish_upload_imports", env)
        endpoint = next(n for n in source.body if getattr(n,"name","") == "pc_upload_complete")
        self.confirm = extract(endpoint, "confirm", env)
        self.reserve(True)

    def reserve(self, new):
        self.env["reserved"] = self.catalogue.reservation.return_value = (self.sha,self.path,new)

    def test_new(self):
        self.confirm()
        self.storage.open.assert_not_called()
        self.catalogue.commit_verified.assert_called_once_with("id", self.sha, self.path, 3, 42)
        self.scan([self.photo])
        self.storage.open.assert_called_once_with(self.path)
        self.catalogue.finish_import.assert_called_once_with("id",self.sha,self.path,True)

    def test_wrong_size(self):
        self.storage.file_stamp.return_value = (4,42)
        with self.assertRaises(ValueError):
            self.confirm()
        self.catalogue.commit_verified.assert_not_called()

    def test_indexed(self):
        self.reserve(False)
        self.storage.open.side_effect = lambda path: io.BytesIO(b"bad")
        with self.assertRaises(ValueError):
            self.confirm()
        self.catalogue.commit_verified.assert_not_called()

    def test_corruption(self):
        self.storage.open.side_effect = lambda path: io.BytesIO(b"bad")
        self.scan([self.photo])
        self.env["_hash_mismatch"].assert_called_once_with(self.photo,self.sha,hashlib.sha256(b"bad").hexdigest())
        self.env["db"].hashes_put_many.assert_called_once_with([("key",self.sha)])
        self.env["_promote_upload_details"].assert_not_called()

if __name__ == "__main__":
    unittest.main()
