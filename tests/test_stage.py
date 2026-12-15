"""Tests for scripts/stage.py (no Quarto needed)."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import stage  # noqa: E402

STAGE = str(Path(stage.__file__))


def rm(p: Path):
    if p.is_symlink() or p.is_file():
        p.unlink()
    elif p.exists():
        shutil.rmtree(p)


def md5(text):
    return hashlib.md5(text.encode()).hexdigest()


class StageTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="test-stage-"))
        self.addCleanup(shutil.rmtree, self.tmp)
        self.root = self.tmp / "hub"
        self.root.mkdir()
        (self.root / "_quarto.yml").write_text(
            "project:\n  type: website\nwebsite:\n  site-url: https://slides.example.org\n")
        self.tree = self.tmp / "tree"
        self.src = self.tree / "_hub" / "source"
        self.src.mkdir(parents=True)
        (self.tree / "index.html").write_text("<title>published</title>")

    def write(self, rel, text=""):
        p = self.src / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return p

    def manifest(self, **over):
        m = {"schema": 1, "kind": "bundle", "quarto": "1.10.18",
             "rendered": "2026-07-09T09:12:44+02:00", "commit": "a" * 40,
             "documents": {"index.qmd": {"output": "index.html",
                                         "formats": ["letterbox-revealjs"]}},
             "main": "index.qmd", "metadata": {"slides-hub": {"slug": "deck"}}}
        m.update(over)
        (self.tree / "_hub" / "manifest.json").write_text(json.dumps(m))
        return m

    def stage(self, **kw):
        kw.setdefault("log", lambda m: None)
        return stage.stage("deck", self.tree, self.root, **kw)


class TestManifest(StageTestCase):
    def test_no_bundle(self):
        shutil.rmtree(self.tree / "_hub")
        self.assertIsNone(stage.read_manifest(self.tree))

    def test_valid(self):
        self.write("index.qmd", "---\nformat: revealjs\n---\n")
        m = self.manifest()
        self.assertEqual(stage.read_manifest(self.tree), m)

    def test_invalid(self):
        self.write("index.qmd", "x")
        cases = [
            ({"schema": 2}, "schema 2, expected 1"),
            ({"kind": "metadata"}, "kind 'metadata'"),
            ({"documents": {}}, "documents must be a non-empty object"),
            ({"main": "other.qmd"}, "main 'other.qmd' isn't one of the documents"),
            ({"documents": {"../x.qmd": {"output": "x.html", "formats": ["html"]}},
              "main": "../x.qmd"}, "unsafe document path"),
            ({"documents": {"index.qmd": {"output": "/etc/x.html", "formats": ["html"]}}},
             "unsafe output path"),
            ({"documents": {"index.qmd": {"output": "a\\b.html", "formats": ["html"]}}},
             "unsafe output path"),
            ({"documents": {"index.qmd": {"output": "index.html", "formats": []}}},
             "formats of index.qmd"),
            ({"documents": {"gone.qmd": {"output": "g.html", "formats": ["html"]}},
              "main": "gone.qmd"}, "document gone.qmd isn't in _hub/source/"),
        ]
        for over, msg in cases:
            self.manifest(**over)
            with self.assertRaises(stage.StageError, msg=str(over)) as cm:
                stage.read_manifest(self.tree)
            self.assertTrue(str(cm.exception).startswith("invalid manifest: "), cm.exception)
            self.assertIn(msg, str(cm.exception))

    def test_unreadable(self):
        (self.tree / "_hub" / "manifest.json").write_text("{not json")
        with self.assertRaisesRegex(stage.StageError, "^invalid manifest: can't read"):
            stage.read_manifest(self.tree)
        (self.tree / "_hub" / "manifest.json").unlink()
        with self.assertRaisesRegex(stage.StageError, "^invalid manifest: can't read"):
            stage.read_manifest(self.tree)

    def test_safe_rel(self):
        for ok in ("index.html", "a/b.html", "presentation/index.html"):
            self.assertTrue(stage.safe_rel(ok), ok)
        for bad in ("", "/x", "../x", "a/../b", "a\\b", "a\0b", None, 3):
            self.assertFalse(stage.safe_rel(bad), bad)


class TestStage(StageTestCase):
    def setUp(self):
        super().setUp()
        self.write("_quarto.yml",
                   "project:\n  type: default\n  output-dir: _site\n  post-render: x.sh\n"
                   "  resources:\n    - backgrounds/particles.html\n"
                   "format:\n  revealjs:\n    embed-resources: true\n    theme: [default, c.scss]\n"
                   "execute:\n  echo: false\n  freeze: true\n"
                   "metadata:\n  author: Me\nbibliography: refs.bib\n"
                   "website:\n  title: Talk\n")
        self.write("index.qmd", "---\nformat: letterbox-revealjs\n---\n\n## Hi\n")
        self.write("extra/page.qmd", "---\nformat: html\n---\n")
        self.write("README.md", "# readme")
        self.write("promo/linkedin.md", "promo")
        self.write("_include.qmd", "included")
        self.write("extra/page.html", "old render")
        self.write("index_old.html", "kept: not an output")
        self.write("backgrounds/particles.html", "p")
        self.write("_extensions/x/y/_extension.yml", "title: y")
        self.write("_site/index.html", "stale output")
        self.write("_quarto-prod.yml", "x: 1")
        self.write("_freeze/index/execute-results/html.json", json.dumps({"hash": "0"}))
        self.write("_freeze/site_libs/x.js", "x")
        os.symlink("README.md", self.src / "link")  # inside the tree: allowed, not copied
        self.manifest(documents={
            "index.qmd": {"output": "index.html", "formats": ["letterbox-revealjs"]},
            "extra/page.qmd": {"output": "extra/page.html", "formats": ["html"]}})

    def test_copy_rules(self):
        r = self.stage(commit="b" * 40, repo="o/t", published="2026-07-09T07:12:44Z")
        d = self.root / "deck"
        self.assertTrue((d / stage.MARKER).is_file())
        for keep in ("index.qmd", "extra/page.qmd", "_include.qmd", "index_old.html",
                     "backgrounds/particles.html", "_extensions/x/y/_extension.yml",
                     "_metadata.yml"):
            self.assertTrue((d / keep).is_file(), keep)
        for gone in ("README.md", "promo/linkedin.md", "extra/page.html", "_quarto.yml",
                     "_site", "_quarto-prod.yml", "_freeze", "link"):
            self.assertFalse((d / gone).exists(), gone)
        self.assertTrue((self.root / "_freeze/deck/index/execute-results/html.json").is_file())
        self.assertFalse((self.root / "_freeze/deck/site_libs").exists())  # moved out
        self.assertEqual(r["main"], "index.qmd")
        self.assertEqual(r["documents"]["extra/page.qmd"],
                         {"output": "extra/page.html", "formats": ["html"]})

    def test_metadata(self):
        self.stage(commit="b" * 40, repo="o/t", published="2026-07-09T07:12:44Z")
        meta = yaml.safe_load((self.root / "deck/_metadata.yml").read_text())
        self.assertNotIn("project", meta)
        self.assertNotIn("website", meta)
        self.assertNotIn("metadata", meta)
        self.assertEqual(meta["author"], "Me")  # metadata: moved to the top level
        self.assertEqual(meta["bibliography"], "refs.bib")
        self.assertEqual(meta["resources"], ["backgrounds/particles.html"])
        self.assertEqual(meta["execute"], {"echo": False, "freeze": "auto"})
        self.assertEqual(meta["format"]["revealjs"],
                         {"embed-resources": False, "theme": ["default", "c.scss"],
                          "self-contained": False})
        for f in ("letterbox-revealjs", "html"):
            self.assertEqual(meta["format"][f], {"embed-resources": False,
                                                 "self-contained": False})
        self.assertIs(meta["search"], False)
        self.assertNotIn("draft", meta)
        self.assertEqual(meta["hub"], {
            "slug": "deck", "repo": "o/t", "commit": "b" * 40,
            "published": "2026-07-09T07:12:44Z",
            "canonical": "https://slides.example.org/deck/", "main": "index.qmd"})

    def test_unlisted_is_draft(self):
        self.manifest(metadata={"slides-hub": {"listed": False}}, documents={
            "index.qmd": {"output": "index.html", "formats": ["revealjs"]}})
        self.stage()
        meta = yaml.safe_load((self.root / "deck/_metadata.yml").read_text())
        self.assertIs(meta["draft"], True)
        self.assertEqual(meta["hub"]["commit"], "a" * 40)  # the manifest's
        self.stage(listed=True)
        self.assertNotIn("draft", yaml.safe_load((self.root / "deck/_metadata.yml").read_text()))

    def test_restage_and_marker(self):
        self.stage()
        (self.root / "deck/junk").write_text("x")
        self.stage()
        self.assertFalse((self.root / "deck/junk").exists())
        shutil.rmtree(self.root / "deck")
        (self.root / "deck").mkdir()
        with self.assertRaisesRegex(stage.StageError, "wasn't made by stage"):
            self.stage()

    def test_unsupported_projects(self):
        self.write("_quarto.yml", "project:\n  type: book\n")
        with self.assertRaisesRegex(stage.StageError, "type `book`"):
            self.stage()
        self.write("_quarto.yml", "project:\n  type: website\nwebsite:\n  navbar:\n"
                                  "    left: [index.qmd]\n")
        with self.assertRaisesRegex(stage.StageError, "navbar: served as published"):
            self.stage()

    def test_no_quarto_yml(self):
        (self.src / "_quarto.yml").unlink()
        self.stage()
        meta = yaml.safe_load((self.root / "deck/_metadata.yml").read_text())
        self.assertEqual(meta["execute"], {"freeze": "auto"})

    def test_bad_slug(self):
        with self.assertRaises(stage.StageError):
            stage.stage("bad slug", self.tree, self.root, log=lambda m: None)

    def test_cli(self):
        p = subprocess.run([sys.executable, STAGE, "deck", "--tree", str(self.tree),
                            "--commit", "c" * 40, "--listed", "false"],
                           cwd=self.root, capture_output=True, text=True)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("quarto render deck/index.qmd --to letterbox-revealjs --use-freezer "
                      "--no-clean", p.stdout)
        meta = yaml.safe_load((self.root / "deck/_metadata.yml").read_text())
        self.assertEqual((meta["hub"]["commit"], meta["draft"]), ("c" * 40, True))
        p = subprocess.run([sys.executable, STAGE, "deck", "--tree", str(self.tmp / "nope")],
                           cwd=self.root, capture_output=True, text=True)
        self.assertEqual(p.returncode, 1)
        self.assertIn("error:", p.stderr)


class TestEmbedResources(StageTestCase):
    def test_front_matter_rewritten_and_fresh_hash_kept_fresh(self):
        text = ("---\nformat:\n  revealjs:\n    embed-resources: true\nself-contained: true\n"
                "x: !expr 1 + 1\n---\n\n## Hi\n")
        self.write("index.qmd", text)
        self.write("other.qmd", "---\nformat:\n  html:\n    embed-resources: true\n---\nx\n")
        self.write("_freeze/index/execute-results/html.json", json.dumps({"hash": md5(text)}))
        self.write("_freeze/other/execute-results/html.json", json.dumps({"hash": "stale"}))
        self.manifest(documents={"index.qmd": {"output": "index.html", "formats": ["revealjs"]},
                                 "other.qmd": {"output": "other.html", "formats": ["html"]}})
        self.stage()
        new = (self.root / "deck/index.qmd").read_text()
        fm = stage.parse_front_matter(stage.front_matter_text(new))
        self.assertIs(fm["format"]["revealjs"]["embed-resources"], False)
        self.assertIs(fm["self-contained"], False)
        self.assertIn("!expr", new)  # unknown tags survive
        self.assertTrue(new.endswith("\n## Hi\n"))
        h = json.loads((self.root / "_freeze/deck/index/execute-results/html.json").read_text())
        self.assertEqual(h["hash"], md5(new))
        h = json.loads((self.root / "_freeze/deck/other/execute-results/html.json").read_text())
        self.assertEqual(h["hash"], "stale")

    def test_untouched_without_embed(self):
        text = "---\nformat: revealjs\n---\n\n## Hi\n"
        self.write("index.qmd", text)
        self.manifest(documents={"index.qmd": {"output": "index.html", "formats": ["revealjs"]}})
        self.stage()
        self.assertEqual((self.root / "deck/index.qmd").read_text(), text)


class TestBundleChecks(StageTestCase):
    """contracts.md, "Amendments after the independent review": project files
    and symlinks."""

    def setUp(self):
        super().setUp()
        self.write("index.qmd", "---\nformat: revealjs\n---\n")
        self.manifest()

    def refused(self, msg):
        with self.assertRaises(stage.StageError) as cm:
            stage.read_manifest(self.tree)
        self.assertEqual(str(cm.exception), msg)
        with self.assertRaises(stage.StageError) as cm:
            self.stage()
        self.assertEqual(str(cm.exception), "deck: " + msg)
        self.assertFalse((self.root / "deck").exists())

    def test_quarto_yaml_is_the_config(self):
        self.write("_quarto.yaml", "project:\n  type: default\n  pre-render: pre.ts\n"
                                   "execute:\n  echo: false\n")
        self.write("pre.ts", "Deno.exit(1)\n")
        self.stage()
        dest = self.root / "deck"
        self.assertFalse((dest / "_quarto.yaml").exists())
        self.assertFalse((dest / "_quarto.yml").exists())
        meta = yaml.safe_load((dest / "_metadata.yml").read_text())
        self.assertEqual(meta["execute"]["echo"], False)
        self.assertNotIn("project", meta)

    def test_quarto_yaml_website_with_navbar_refused(self):
        self.write("_quarto.yaml", "project:\n  type: website\nwebsite:\n  navbar:\n    left: [a.qmd]\n")
        with self.assertRaises(stage.StageError):
            self.stage()

    def test_both_config_files_invalid(self):
        self.write("_quarto.yml", "project:\n  type: default\n")
        self.write("_quarto.yaml", "project:\n  type: default\n")
        with self.assertRaises(stage.StageError) as cm:
            self.stage()
        self.assertIn("both _quarto.yml and _quarto.yaml", str(cm.exception))

    def test_metadata_yaml_not_copied(self):
        self.write("_metadata.yaml", "format:\n  revealjs:\n    embed-resources: true\n")
        self.stage()
        self.assertFalse((self.root / "deck/_metadata.yaml").exists())
        meta = yaml.safe_load((self.root / "deck/_metadata.yml").read_text())
        self.assertFalse(meta["format"]["revealjs"]["embed-resources"])

    def test_nested_project_files(self):
        for rel in ("sub/_quarto.yml", "a/b/_quarto.yaml", "sub/_quarto-prod.yml",
                    "deep/er/_quarto-x.yaml", "_freeze/x/_quarto.yml"):
            with self.subTest(rel=rel):
                p = self.write(rel, "project:\n  pre-render: x.ts\n")
                try:
                    self.refused(f"nested Quarto project: _hub/source/{rel}")
                finally:
                    p.unlink()
        # at the root a profile file is fine (left out of the copy)
        self.write("_quarto-prod.yml", "x: 1\n")
        self.stage()

    def test_symlinked_bundle_dirs(self):
        outside = self.tmp / "outside"
        shutil.copytree(self.tree / "_hub", outside)
        for rel in ("_hub", "_hub/source", "_hub/source/_freeze"):
            with self.subTest(rel=rel):
                rm(self.tree / "_hub")
                shutil.copytree(outside, self.tree / "_hub")
                (outside / "source/_freeze").mkdir(exist_ok=True)
                target = self.tree / rel
                rm(target)
                os.symlink(outside / Path(rel).relative_to("_hub") if rel != "_hub"
                           else outside, target)
                self.refused(f"symlink in bundle: {rel}")
        # inside the tree is no better for these three
        rm(self.tree / "_hub")
        shutil.copytree(outside, self.tree / "_hub")
        shutil.rmtree(self.tree / "_hub/source/_freeze", ignore_errors=True)
        (self.tree / "frz").mkdir()
        os.symlink("../../frz", self.tree / "_hub/source/_freeze")
        self.refused("symlink in bundle: _hub/source/_freeze")

    def test_symlink_pointing_outside(self):
        secret = self.tmp / "secret.txt"
        secret.write_text("secret")
        for rel, target in (("leak.txt", secret), ("img/leak", self.tmp),
                            ("rel.txt", "../../../secret.txt")):
            with self.subTest(rel=rel):
                p = self.src / rel
                p.parent.mkdir(parents=True, exist_ok=True)
                os.symlink(target, p)
                try:
                    self.refused(f"symlink in bundle: _hub/source/{rel}")
                finally:
                    p.unlink()

    def test_symlink_inside_tree_not_followed(self):
        self.write("real.txt", "real")
        os.symlink("real.txt", self.src / "alias.txt")
        os.symlink("../index.html", self.tree / "_hub/up.html")
        self.stage()
        self.assertTrue((self.root / "deck/real.txt").is_file())
        self.assertFalse((self.root / "deck/alias.txt").exists())


class TestSiteLibs(StageTestCase):
    """contracts.md, "Widget libraries in website talks"."""

    HEADER = ('<script src="site_libs/w-1.0/w.js"></script>\n'
              '<link href="site_libs/w-1.0/w.css" rel="stylesheet" />\n'
              '<script src="site_libs/quarto-html/q.js"></script>\n'
              '<script src="site_libs/revealjs/r.js"></script>\n'
              '<link href="site_libs/bootstrap/b.css" rel="stylesheet" />\n'
              '<script src="site_libs/clipboard/c.js"></script>\n'
              '<a data-src="site_libs/w-1.0/x">not src or href</a>\n')

    def setUp(self):
        super().setUp()
        self.write("_quarto.yml", "project:\n  type: website\n")
        self.write("index.qmd", "---\nformat: revealjs\n---\n")
        self.write("sub/talk.qmd", "---\nformat: revealjs\n---\n")
        for doc in ("index", "sub/talk"):
            self.write(f"_freeze/{doc}/execute-results/html.json", json.dumps(
                {"hash": "0", "result": {"includes": {"include-in-header": [self.HEADER]}}}))
        for lib in ("w-1.0", "unused-2.0", "quarto-html", "revealjs", "bootstrap",
                    "clipboard"):
            self.write(f"_freeze/site_libs/{lib}/f.js", lib)
        self.write("_freeze/site_libs/w-1.0/w.css", "css")
        self.manifest(documents={
            "index.qmd": {"output": "index.html", "formats": ["revealjs"]},
            "sub/talk.qmd": {"output": "sub/talk.html", "formats": ["revealjs"]}})
        self.hub_libs = self.root / "_freeze/site_libs"

    def header(self, doc):
        j = json.loads((self.root / f"_freeze/deck/{doc}/execute-results/html.json").read_text())
        return j["result"]["includes"]["include-in-header"][0]

    def test_copied_and_rewritten(self):
        self.stage()
        self.assertEqual(sorted(p.name for p in self.hub_libs.iterdir()), ["w-1.0"])
        self.assertEqual((self.hub_libs / "w-1.0/w.css").read_text(), "css")
        self.assertFalse((self.root / "_freeze/deck/site_libs").exists())
        index = self.header("index")
        self.assertIn('src="../site_libs/w-1.0/w.js"', index)
        self.assertIn('href="../site_libs/w-1.0/w.css"', index)
        self.assertIn('src="../site_libs/revealjs/r.js"', index)
        self.assertIn('data-src="site_libs/w-1.0/x"', index)
        self.assertNotIn('"site_libs/w-1.0/w', index)
        talk = self.header("sub/talk")
        self.assertIn('src="../../site_libs/w-1.0/w.js"', talk)
        self.assertIn('href="../../site_libs/w-1.0/w.css"', talk)

    def test_identical_library_already_present(self):
        (self.hub_libs / "w-1.0").mkdir(parents=True)
        (self.hub_libs / "w-1.0/f.js").write_text("w-1.0")
        (self.hub_libs / "w-1.0/w.css").write_text("css")
        self.stage()
        self.assertEqual(sorted(p.name for p in (self.hub_libs / "w-1.0").iterdir()),
                         ["f.js", "w.css"])

    def test_different_library_is_a_conflict(self):
        for extra in ({"w.css": "other"}, {"more.js": "x"}):
            with self.subTest(extra=extra):
                shutil.rmtree(self.hub_libs, ignore_errors=True)
                (self.hub_libs / "w-1.0").mkdir(parents=True)
                (self.hub_libs / "w-1.0/f.js").write_text("w-1.0")
                (self.hub_libs / "w-1.0/w.css").write_text("css")
                for name, text in extra.items():
                    (self.hub_libs / "w-1.0" / name).write_text(text)
                with self.assertRaises(stage.StageError) as cm:
                    self.stage()
                self.assertEqual(str(cm.exception), "deck: site_libs conflict: w-1.0")

    def test_no_site_libs(self):
        shutil.rmtree(self.src / "_freeze/site_libs")
        self.stage()
        self.assertFalse(self.hub_libs.exists())
        self.assertIn('src="../site_libs/w-1.0/w.js"', self.header("index"))


class TestHelpers(unittest.TestCase):
    def test_front_matter_text(self):
        self.assertEqual(stage.front_matter_text("---\na: 1\n---\nbody"), "a: 1")
        self.assertEqual(stage.front_matter_text("﻿---\r\na: 1\r\n...\r\n"), "a: 1")
        self.assertIsNone(stage.front_matter_text("no front matter"))
        self.assertIsNone(stage.front_matter_text(None))

    def test_deck_metadata(self):
        project = {"project": {"type": "default"}, "author": "P",
                   "metadata": {"categories": ["a"], "date": "2020-01-01"},
                   "format": "revealjs"}
        front = {"title": "Xaringan title", "date": "2019-07-10", "output": "x",
                 "slides-hub": {"slug": "s"}}
        meta = stage.deck_metadata(project, front)
        self.assertEqual(meta, {"pagetitle": "Xaringan title", "title": "Xaringan title",
                                "author": "P", "date": "2019-07-10", "categories": ["a"],
                                "slides-hub": {"slug": "s"}})
        self.assertEqual(stage.deck_metadata(None, {"pagetitle": "P", "title": "T"})["pagetitle"],
                         "P")

    def test_copy_freeze_prunes_unused_libs(self):
        t = Path(tempfile.mkdtemp())
        try:
            src = t / "_freeze"
            res = src / "index/execute-results"
            res.mkdir(parents=True)
            (res / "html.json").write_text('{"x": "index_files/libs/used-1.0/a.js"}')
            for lib in ("used-1.0", "unused-2.0"):
                (src / "index/libs" / lib).mkdir(parents=True)
            stage.copy_freeze(src, t / "out")
            self.assertTrue((t / "out/index/libs/used-1.0").is_dir())
            self.assertFalse((t / "out/index/libs/unused-2.0").exists())
        finally:
            shutil.rmtree(t)


if __name__ == "__main__":
    unittest.main()
