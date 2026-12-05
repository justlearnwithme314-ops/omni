"""The `only_extensions` profile setting: a minimal profile that loads just the extensions it names. Offline."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from test_capabilities import CapCase  # noqa: E402
from src.pi import resources as res  # noqa: E402


def package(root: Path, folder: str, name: str, entries=("index.ts",)) -> Path:
    d = root / folder
    (d / "src").mkdir(parents=True)
    (d / "package.json").write_text(json.dumps({"name": name, "pi": {"extensions": [f"./src/{e}" for e in entries]}}))
    for e in entries:
        (d / "src" / e).write_text("export default function () {}\n")
    return d


class TestMatching(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="omni-only-ext-"))

    def test_names_match_folder_file_or_package_name(self):
        d = package(self.root, "pi-antigravity", "pi-antigravity", ("index.ts", "google-search.ts"))
        scoped = package(self.root, "weird-folder", "@someone/pi-lens")
        self.assertTrue(res.extension_name_matches(d / "src" / "index.ts", ["pi-antigravity"]))
        self.assertTrue(res.extension_name_matches(d / "src" / "google-search.ts", ["PI-ANTIGRAVITY"]))
        self.assertTrue(res.extension_name_matches(scoped / "src" / "index.ts", ["pi-lens"]))           # package name
        self.assertTrue(res.extension_name_matches(scoped / "src" / "index.ts", ["@someone/pi-lens"]))
        self.assertFalse(res.extension_name_matches(scoped / "src" / "index.ts", ["pi-antigravity"]))
        single = self.root / "solo.ts"
        single.write_text("")
        self.assertTrue(res.extension_name_matches(single, ["solo"]))

    def test_one_copy_per_package_keeps_the_last(self):
        a = package(self.root / "bundled", "pi-antigravity", "pi-antigravity", ("index.ts", "x.ts"))
        b = package(self.root / "installed", "pi-antigravity", "pi-antigravity", ("index.ts", "x.ts"))
        other = package(self.root, "other", "other")
        paths = [a / "src" / "index.ts", a / "src" / "x.ts", other / "src" / "index.ts", b / "src" / "index.ts", b / "src" / "x.ts"]
        self.assertEqual(res.one_copy_per_package(paths), [other / "src" / "index.ts", b / "src" / "index.ts", b / "src" / "x.ts"])


class TestProfileSetting(CapCase):
    def write(self, **extra):
        (self.profiles / "pp.json").write_text(json.dumps({"name": "pp", "extends": "pure", **extra}))

    def test_flags(self):
        self.write(only_extensions=["pi-antigravity"])
        s = self.session(profile="pp", no_extensions=False, omni_plugin_dir=str(self.dir))
        self.assertEqual(s._only_extensions(), ["pi-antigravity"])
        self.assertFalse(s.opts.no_extensions)                    # pure turns extensions off; the allowlist turns them back on
        self.assertEqual(s.opts.omni_plugin_dir, str(self.dir))
        self.write(only_extensions="pi-antigravity, pi-lens")
        self.assertEqual(self.session(profile="pp", no_extensions=False)._only_extensions(), ["pi-antigravity", "pi-lens"])
        self.write()
        plain = self.session(profile="pp", no_extensions=False, omni_plugin_dir=str(self.dir))
        self.assertEqual(plain._only_extensions(), [])
        self.assertTrue(plain.opts.no_extensions)                 # plain pure stays extension-free
        self.assertIsNone(plain.opts.omni_plugin_dir)

    def test_your_own_no_extensions_flag_still_wins(self):
        self.write(only_extensions=["pi-antigravity"])
        self.assertTrue(self.session(profile="pp", no_extensions=True).opts.no_extensions)


if __name__ == "__main__":
    unittest.main()
