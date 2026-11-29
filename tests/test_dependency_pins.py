"""Keep standalone client install specifications aligned with the CI requirements."""
import ast
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[1]


class DependencyPinsTests(unittest.TestCase):
    def test_client_pins_match_windows_ci(self):
        pinned = {}
        for line in (ROOT / "tests/requirements-windows.txt").read_text(encoding="utf-8").splitlines():
            if "==" in line:
                key, value = line.split("==", 1)
                pinned[key.lower()] = value
        for path in ("pc/photocloud_pc.pyw", "backup/photocloud_backup.pyw"):
            tree = ast.parse((ROOT / path).read_text(encoding="utf-8"))
            deps = next(ast.literal_eval(node.value) for node in tree.body
                        if isinstance(node, ast.Assign)
                        and any(isinstance(t, ast.Name) and t.id == "DEPS" for t in node.targets))
            for _, spec in deps:
                with self.subTest(path=path, requirement=spec):
                    self.assertRegex(spec, r"^[A-Za-z0-9_-]+==[^=<>!~*; ]+$")
                    key, version = spec.split("==")
                    self.assertEqual(pinned.get(key.lower()), version,
                                     "Update the standalone client's DEPS and VERSION when changing Windows requirements")

    def test_workflows_use_commit_shas(self):
        for path in (ROOT / ".github/workflows").glob("*.yml"):
            for action, ref in re.findall(r"uses:\s*([\w.-]+/[\w./-]+)@([^\s#]+)", path.read_text(encoding="utf-8")):
                with self.subTest(path=path.name, action=action):
                    self.assertRegex(ref, r"^[0-9a-f]{40}$")
