import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "prune-deck.py"
spec = importlib.util.spec_from_file_location("prune_deck", SCRIPT)
prune = importlib.util.module_from_spec(spec)
spec.loader.exec_module(prune)

try:
    import PIL  # noqa: F401
    HAVE_PIL = True
except ImportError:
    HAVE_PIL = False


def write(root, rel, data="x"):
    p = Path(root, rel)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data if isinstance(data, bytes) else data.encode())


def build(root):
    write(root, "index.html", """<html><head>
<link rel="stylesheet" href="libs/style.css">
<script src="libs/app.js"></script></head><body>
<img src="resources/my%20photo.png">
<img srcset="img/small.jpg 1x, img/big.jpg 2x" src="img/small.jpg">
<section data-background-image="img/bg.jpg"></section>
<textarea id="source">
![](resources/md-image.png)
</textarea>
<a href="other.html#top?x=1">more</a>
<img src="https://example.com/remote.png">
</body></html>""")
    write(root, "other.html", '<img src="img/from-other.png">')
    write(root, "libs/style.css", '@import "extra.css";\nbody{background:url("../img/css-bg.png")}')
    write(root, "libs/extra.css", "p{background:url(fonts/f.woff)}")
    write(root, "libs/fonts/f.woff", "font")
    write(root, "libs/app.js", 'var x = "data/table.csv"; var y = "../img/js-named.png";\n//# sourceMappingURL=app.js.map')
    write(root, "libs/app.js.map", "{}")
    for f in ["resources/my photo.png", "resources/md-image.png", "img/small.jpg", "img/big.jpg", "img/bg.jpg",
              "img/from-other.png", "img/css-bg.png", "img/js-named.png", "data/table.csv"]:
        write(root, f, "data")
    # unreferenced
    write(root, "libs/vis/vis.min.js", "a" * 1000)
    write(root, "libs/vis/img/delete.png", "png")
    write(root, "resources/unused_plotly.html", "<html></html>")
    # protected
    write(root, "CNAME", "example.com")
    write(root, ".nojekyll", "")
    write(root, "_hub/meta.json", "{}")


def run(*args):
    return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True)


def git(root, *a):
    return subprocess.run(["git", "-C", root, "-c", "user.name=t", "-c", "user.email=t@t", *a],
                          capture_output=True, text=True, check=True)


def commit_all(root):
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")


class PruneTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        build(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def unref(self, *extra):
        r = run(self.root, "--json", *extra)
        self.assertEqual(r.returncode, 0, r.stderr)
        data = json.loads(r.stdout)
        return data, {x["path"] for x in data["unreferenced"]}

    def test_reports_only_unreferenced(self):
        _, un = self.unref()
        self.assertEqual(un, {"libs/vis/vis.min.js", "libs/vis/img/delete.png", "resources/unused_plotly.html"})

    def test_reference_kinds_kept(self):
        _, un = self.unref()
        for kept in ["resources/my photo.png", "img/big.jpg", "img/bg.jpg", "img/css-bg.png", "libs/extra.css",
                     "libs/fonts/f.woff", "img/js-named.png", "data/table.csv", "resources/md-image.png",
                     "img/from-other.png", "libs/app.js.map"]:
            self.assertNotIn(kept, un)

    def test_entry_restricts_start(self):
        write(self.root, "orphan.html", "<p>")
        _, un = self.unref("--entry", "index.html")
        self.assertIn("orphan.html", un)
        self.assertNotIn("other.html", un)  # linked from index
        _, un = self.unref()  # default: every root html is an entry
        self.assertNotIn("orphan.html", un)

    def test_protected_never_listed(self):
        _, un = self.unref()
        for p in un:
            self.assertFalse(p.startswith((".git/", "_hub/")) or p in ("CNAME", ".nojekyll"))

    def test_report_only_deletes_nothing(self):
        before = sorted(prune.walk(self.root))
        run(self.root)
        self.assertEqual(before, sorted(prune.walk(self.root)))

    def test_apply_refuses_without_git(self):
        r = run(self.root, "--apply")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not a git work tree", r.stderr)
        self.assertTrue(Path(self.root, "libs/vis/vis.min.js").exists())

    def test_apply_refuses_dirty_tree(self):
        commit_all(self.root)
        write(self.root, "new.txt", "dirty")
        r = run(self.root, "--apply")
        self.assertEqual(r.returncode, 1)
        self.assertIn("uncommitted", r.stderr)
        self.assertTrue(Path(self.root, "libs/vis/vis.min.js").exists())

    def test_apply_deletes_in_clean_tree(self):
        commit_all(self.root)
        r = run(self.root, "--apply")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertFalse(Path(self.root, "libs/vis").exists())  # empty dirs pruned
        self.assertFalse(Path(self.root, "resources/unused_plotly.html").exists())
        for kept in ["index.html", "CNAME", ".nojekyll", "_hub/meta.json", "img/big.jpg"]:
            self.assertTrue(Path(self.root, kept).exists(), kept)
        self.assertIn("deleted", r.stdout)

    @unittest.skipUnless(HAVE_PIL, "Pillow not installed")
    def test_recompress(self):
        import random
        from PIL import Image
        random.seed(1)
        im = Image.new("RGB", (2400, 1600))
        im.putdata([(random.randrange(256), random.randrange(256), random.randrange(256))
                    for _ in range(2400 * 1600)])
        im.save(Path(self.root, "img/big.jpg"), quality=98)
        self.assertGreater(os.path.getsize(Path(self.root, "img/big.jpg")), 300 * 1024)
        data, _ = self.unref()
        self.assertEqual([p["path"] for p in data["photos_over_300kb"]], ["img/big.jpg"])
        self.assertIsNotNone(data["photos_over_300kb"][0]["new_bytes"])
        commit_all(self.root)
        r = run(self.root, "--apply", "--recompress")
        self.assertEqual(r.returncode, 0, r.stderr)
        with Image.open(Path(self.root, "img/big.jpg")) as out:
            self.assertEqual(max(out.size), 1920)

    def test_helpers(self):
        self.assertIsNone(prune.clean("https://x.org/a.png"))
        self.assertIsNone(prune.clean("//cdn/x.js"))
        self.assertEqual(prune.clean("a/b.png?v=2#x"), "a/b.png")


if __name__ == "__main__":
    unittest.main()
