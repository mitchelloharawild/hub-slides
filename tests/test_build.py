"""Tests for scripts/build.py.

The integration tests render fixture decks with Quarto (no network: --no-remote
and file:// repositories). R is never run: build.py blocks it, and the frozen
fixture carries its results. They are skipped if Quarto isn't installed.

TestBuild covers every row of building.md's "When a deck can't be rendered"
and of contracts.md's outcome.json cases (see the test names); TestUnfetchable
the "more than three unfetchable" rule.
"""

import contextlib
import datetime as dt
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures"))
import helpers  # noqa: E402

sys.path.insert(0, str(helpers.SCRIPTS))
import build  # noqa: E402

HAVE_QUARTO = shutil.which("quarto") is not None
BUILD = str(helpers.SCRIPTS / "build.py")


def run_build(hub: Path, *args, github_output: Path | None = None, env_extra=None):
    env = dict(os.environ)
    for k in ("GITHUB_REPOSITORY", "GITHUB_OUTPUT", "GITHUB_ACTIONS", "HUB_REPO_URL_BASE"):
        env.pop(k, None)
    if github_output:
        env["GITHUB_OUTPUT"] = str(github_output)
    env.update(env_extra or {})
    return subprocess.run([sys.executable, BUILD, "--pins", "pins.json", "--no-remote", *args],
                          cwd=hub, env=env, capture_output=True, text=True)


def gh_output(path: Path) -> dict:
    return dict(line.split("=", 1) for line in path.read_text().splitlines() if line)


XARINGAN_FM = ("title: My talk from main\ndate: 2019-07-10\nauthor: Someone Else\n"
               "categories: [old]\nhub:\n  slug: xar\n")


# ---------------------------------------------------------------------------
# unit tests


class TestLinkCheck(unittest.TestCase):
    def setUp(self):
        self.site = Path(tempfile.mkdtemp(prefix="test-links-"))
        (self.site / "d/sub").mkdir(parents=True)
        (self.site / "site_libs/quarto").mkdir(parents=True)
        (self.site / "site_libs/quarto/q.js").write_text("")
        (self.site / "d/fig.png").write_text("")

    def tearDown(self):
        shutil.rmtree(self.site)

    def test_links(self):
        (self.site / "d/index.html").write_text(
            '<a href="#x">a</a><a href="https://e.org/x.pdf">b</a><a href="mailto:a@b">c</a>'
            '<img src="data:image/png;base64,AA"><a href="../about.html">hub page</a>'
            '<script src="../site_libs/quarto/q.js"></script>'
            '<script src="../site_libs/quarto/missing.js"></script>'
            '<img src="fig.png?v=1#frag"><img data-src="lazy.png"><a href="sub/">sub</a>'
            '<img src="../shared/abc-x.png"><a href="${e}">template</a>')
        self.assertEqual(sorted(build.check_links(self.site, "d")), [
            "d/index.html -> ../shared/abc-x.png",
            "d/index.html -> ../site_libs/quarto/missing.js",
            "d/index.html -> lazy.png",
            "d/index.html -> sub/",
        ])
        # as published: only the deck's own folder counts
        self.assertEqual(sorted(build.check_links(self.site, "d", scope_extra=())),
                         ["d/index.html -> lazy.png", "d/index.html -> sub/"])


class TestHelpers(unittest.TestCase):
    def test_load_redirects(self):
        """Invalid redirects are skipped with a warning, never fatal; a deck wins."""
        t = Path(tempfile.mkdtemp(prefix="test-redirects-"))
        self.addCleanup(shutil.rmtree, t, ignore_errors=True)
        cfg = t / "_quarto.yml"
        decks = {"deck-a": {}, "deck-b": {}}

        def load(text):
            cfg.write_text(text)
            warnings = []
            with contextlib.redirect_stderr(io.StringIO()):
                return build.load_redirects(t, decks, warnings), warnings

        self.assertEqual(load("hub:\n  redirects:\n    old-a: deck-a\n"),
                         ({"old-a": "deck-a"}, []))
        got, warnings = load("hub:\n  redirects:\n    old-a: deck-a\n    old: gone\n"
                             "    Deck-B: deck-a\n    bad_old: deck-a\n    lst: [x]\n")
        self.assertEqual(got, {"old-a": "deck-a"})
        self.assertEqual(warnings, [
            "invalid redirect, skipped: old: gone isn't a current deck",
            "invalid redirect, skipped: Deck-B is a current deck's slug",
            "invalid redirect, skipped: 'bad_old' doesn't match ^[A-Za-z0-9][A-Za-z0-9-]*$",
            "invalid redirect, skipped: lst: ['x'] isn't a current deck"])
        got, warnings = load("hub:\n  redirects: [old-a, deck-a]\n")
        self.assertEqual((got, len(warnings)), ({}, 1))
        self.assertIn("must be a map; no redirects written", warnings[0])
        got, warnings = load("hub: [\n")
        self.assertEqual((got, len(warnings)), ({}, 1))
        self.assertIn("can't read _quarto.yml", warnings[0])
        self.assertEqual(load("hub:\n  redirects:\n"), ({}, []))
        cfg.unlink()
        self.assertEqual(build.load_redirects(t, decks, []), {})

    def test_load_analytics(self):
        """A bad `hub: analytics:` is skipped with a warning, never fatal."""
        t = Path(tempfile.mkdtemp(prefix="test-analytics-"))
        self.addCleanup(shutil.rmtree, t, ignore_errors=True)
        cfg = t / "_quarto.yml"

        def load(text):
            cfg.write_text(text)
            warnings = []
            with contextlib.redirect_stderr(io.StringIO()):
                return build.load_analytics(t, warnings), warnings

        url = "https://track.example.org/js/pa-x.js"
        self.assertEqual(load(f"hub:\n  analytics: {url}\n"), (url, []))
        self.assertEqual(load("hub:\n  redirects: {}\n"), (None, []))
        for bad in ("http://track.example.org/js/pa-x.js", "https://x.org/a.js\"><b",
                    "[a, b]", "https://x.org/page"):
            got, warnings = load(f"hub:\n  analytics: '{bad}'\n" if "[" not in bad
                                 else f"hub:\n  analytics: {bad}\n")
            self.assertEqual((got, len(warnings)), (None, 1), bad)
            self.assertIn("invalid analytics, skipped", warnings[0])
        self.assertEqual(load("hub: [\n"), (None, []))
        cfg.unlink()
        self.assertEqual(build.load_analytics(t, []), None)

    def test_add_analytics(self):
        """Every served page once; not libraries, embedded pages or redirects."""
        site = Path(tempfile.mkdtemp(prefix="test-analytics-site-"))
        self.addCleanup(shutil.rmtree, site, ignore_errors=True)
        page = "<!DOCTYPE html><html><head><title>t</title></head><body>x</body></html>"
        files = {
            "index.html": page,
            "deck/index.html": page,
            "deck/sub/extra.htm": page.replace("</head>", "</HEAD >"),
            "deck/nohead.html": "<html><body class='a'>x</body></html>",
            "plugin/index.html": page,          # a deck's slug may be any name
            "old/index.html": build.redirect_html("deck", "https://s.org/"),
            "deck/talk/index.html": build.entry_redirect_html("talk.html"),
            "site_libs/x/a.html": page,
            "shared/a.html": page,
            "deck/plugin/notes/speaker-view.html": page,
            "deck/libs/remark/a.html": page,
            "deck/index_files/figure-html/widgets/w.html": page,
            "deck/fragment.html": "<p>no head or body</p>",
        }
        for rel, text in files.items():
            (site / rel).parent.mkdir(parents=True, exist_ok=True)
            (site / rel).write_text(text)
        latin1 = site / "deck/latin1.html"
        latin1.write_bytes(b"<html><head><title>caf\xe9</title></head><body></body></html>")
        url = "https://track.example.org/js/pa-x.js"
        self.assertEqual(build.add_analytics(site, url), 6)
        got = {rel for rel in [*files, "deck/latin1.html"]
               if build.ANALYTICS_MARKER in (site / rel).read_bytes().decode("latin-1")}
        self.assertEqual(got, {"index.html", "deck/index.html", "deck/sub/extra.htm",
                               "deck/nohead.html", "plugin/index.html", "deck/latin1.html"})
        text = (site / "deck/index.html").read_text()
        self.assertLess(text.index(build.ANALYTICS_MARKER), text.index("</head>"))
        self.assertIn(f's.src = "{url}";', text)
        self.assertIn("if (window.top === window.self)", text)
        self.assertIn("<body class='a'>", (site / "deck/nohead.html").read_text())
        self.assertTrue(latin1.read_bytes().startswith(b"<html><head><title>caf\xe9</title>"))
        # a second run changes nothing
        self.assertEqual(build.add_analytics(site, url), 0)
        self.assertEqual(
            (site / "deck/index.html").read_text().count(build.ANALYTICS_MARKER), 1)

    def test_diagnose(self):
        out = "[1/1] d/index.qmd\n\nUnable to locate an installed version of R.\n"
        self.assertEqual(build.diagnose(out, "d/index.qmd"),
                         "frozen results missing or out of date for d/index.qmd")
        self.assertTrue(build.diagnose("ERROR: x\n", "d/index.qmd").startswith(
            "quarto render d/index.qmd failed:"))

    def test_norm_date(self):
        self.assertEqual(build.norm_date(dt.date(2026, 7, 9)), "2026-07-09")
        self.assertEqual(build.norm_date("2026-07-09T10:00:00+02:00"), "2026-07-09")
        self.assertEqual(build.norm_date("23 July 2018"), "2018-07-23")
        self.assertEqual(build.norm_date("July 23, 2018"), "2018-07-23")
        self.assertIsNone(build.norm_date("today"))
        self.assertIsNone(build.norm_date(None))

    def test_author_names(self):
        self.assertEqual(build.author_names("A"), ["A"])
        self.assertEqual(build.author_names([{"name": "A"}, "B",
                                             {"name": {"given": "C", "family": "D"}},
                                             {"name": {"literal": "E F"}}]),
                         ["A", "B", "C D", "E F"])
        self.assertEqual(build.author_names({"name": "A"}), ["A"])

    def test_deck_path(self):
        self.assertEqual(build.deck_path("d", "preview.png"), "/d/preview.png")
        self.assertEqual(build.deck_path("d", "./img/p.png"), "/d/img/p.png")
        self.assertEqual(build.deck_path("d", "/p.png"), "/d/p.png")
        self.assertEqual(build.deck_path("d", "https://e.org/p.png"), "https://e.org/p.png")
        self.assertIsNone(build.deck_path("d", "../x.png"))

    def test_listing_links(self):
        ok = ["https://e.org/a?x=1&y=2", "http://e.org", "mailto:me@e.org", "HTTPS://E.ORG",
              "/d/preview.png", "img/p.png", "#notes"]
        bad = ["javascript:alert(1)", " JavaScript:alert(1)", "data:image/png;base64,xx",
               "vbscript:x", "file:///etc/passwd", "//evil.example/x", "java\tscript:x",
               "", None, 3]
        for ref in ok:
            self.assertEqual(build.listing_link(ref), ref)
        for ref in bad:
            self.assertIsNone(build.listing_link(ref), ref)
        t = Path(tempfile.mkdtemp(prefix="test-talks-"))
        self.addCleanup(shutil.rmtree, t)
        items = [{"title": "A", "date": "2026-01-01", "href": "/a/", "path": "/a/",
                  "image": "javascript:alert(1)",
                  "links": [{"text": "x", "href": "javascript:alert(2)"},
                            {"text": "y", "href": "https://e.org/y"},
                            {"text": "z", "href": "data:text/html,hi"}],
                  "video": "javascript:alert(3)",
                  "source": "https://github.com/o/a"},
                 {"title": "B", "date": "2025-01-01", "href": "/b/", "path": "/b/",
                  "video": "/b/local.mp4"},
                 {"title": "C", "date": "2024-01-01", "href": "/c/", "path": "/c/",
                  "video": "https://youtu.be/c"}]
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            out = build.write_talks(t, items)
        self.assertIn("dropped 5 link(s)", err.getvalue())
        written = yaml.safe_load((t / "_data/talks.yml").read_text())
        self.assertEqual(written, out)
        self.assertNotIn("image", written[0])
        self.assertEqual(written[0]["links"], [{"text": "y", "href": "https://e.org/y"}])
        self.assertEqual(written[0]["href"], "/a/")
        self.assertNotIn("video", written[0])
        self.assertNotIn("video", written[1])
        self.assertEqual(written[2]["video"], "https://youtu.be/c")

    def test_listing_template_escapes_attributes(self):
        ejs = (helpers.REPO_ROOT / "_listing/talks.ejs")
        if not ejs.is_file():
            self.skipTest("the hub's _listing/ isn't in this tree")
        text = ejs.read_text()
        for attr in ("href", "src"):
            self.assertNotRegex(text, attr + r'="<%-')
        self.assertNotIn("bi-<%-", text)

    def test_exempt_from_check(self):
        for rel in ("site_libs/x.js", "index_files/libs/revealjs/a.js", "search.json",
                    "CNAME", ".nojekyll", "a/b.css.map", "sitemap.xml", "robots.txt"):
            self.assertTrue(build.exempt_from_check(rel), rel)
        for rel in ("index.html", "index_files/figure-revealjs/x.png", "data/x.csv"):
            self.assertFalse(build.exempt_from_check(rel), rel)

    def test_page_title(self):
        d = Path(tempfile.mkdtemp())
        try:
            p = d / "i.html"
            p.write_text("<html><head><title>My deck</title></head><h1>H</h1></html>")
            self.assertEqual(build.page_title(p), "My deck")
            p.write_text("<html><head><title>index</title></head><h2>First <em>h</em></h2></html>")
            self.assertEqual(build.page_title(p), "First h")
            p.write_text("<title>index</title><textarea id='source'>class: x\n\n"
                         "# Xaringan title\n---\n## two</textarea>")
            self.assertEqual(build.page_title(p), "Xaringan title")
            p.write_text("<title>index</title>")
            self.assertIsNone(build.page_title(p))
        finally:
            shutil.rmtree(d)

    def test_slug_status(self):
        s = build.slug_status
        self.assertEqual(s("a", {}, set()),
                         {"path": "a", "declared": None, "mismatch": False, "reason": None})
        self.assertFalse(s("a", {"hub": {"slug": "a"}}, set())["mismatch"])
        self.assertTrue(s("a", {"hub": {"slug": "A"}}, set())["mismatch"])
        r = s("a", {"hub": {"slug": "bad slug"}}, set())
        self.assertTrue(r["mismatch"])
        self.assertIn("invalid slug", r["reason"])
        self.assertIn("reserved", s("about", {"hub": {"slug": "about"}}, set())["reason"])
        self.assertIn("reserved", s("x", {"hub": {"slug": "scripts2"}}, {"scripts2"})["reason"])

    def test_listing_item_fallbacks(self):
        d = Path(tempfile.mkdtemp())
        try:
            (d / "index.html").write_text("<title>index</title><h1>Heading title</h1>")
            (d / "preview.jpg").write_text("")
            rec = {"metadata": {"citation": {"event-date": "2020-02-03"}}, "serve_root": d,
                   "entry": "index.html", "url": "https://github.com/o/talk-x.git",
                   "published": "2021-01-01T00:00:00Z", "rendered": None, "form": "published"}
            item, used = build.listing_item(d, "x", rec)
            self.assertEqual(used, ["title", "date", "image", "author"])
            self.assertEqual(item["title"], "Heading title")
            self.assertEqual(item["date"], "2020-02-03")
            self.assertEqual(item["year"], 2020)
            self.assertEqual(item["image"], "/x/preview.jpg")
            self.assertEqual(item["author"], [build.SITE_AUTHOR])
            self.assertEqual(item["source"], "https://github.com/o/talk-x")
            self.assertEqual(item["href"], "/x/")
            self.assertEqual(item["path"], "/x/")
            rec["metadata"] = {}
            item, used = build.listing_item(d, "x", rec)
            self.assertEqual(item["date"], "2021-01-01")  # the commit's date
            (d / "img").mkdir()
            (d / "img" / "p.png").write_text("")
            rec["metadata"] = {"citation": {"title": "Cited"}, "pagetitle": "P", "title": "T",
                               "keywords": "a, b", "abstract": "Abs", "date": "2019-01-02",
                               "image": "img/p.png", "author": "Me",
                               "other-links": [{"text": "Paper", "href": "paper.pdf"},
                                               {"text": "no href"}]}
            item, used = build.listing_item(d, "x", rec)
            self.assertEqual(used, [])
            self.assertEqual((item["title"], item["categories"], item["description"]),
                             ("Cited", ["a", "b"], "Abs"))
            self.assertEqual(item["links"], [{"text": "Paper", "href": "/x/paper.pdf"}])
            self.assertIsNone(item["video"])
            rec["metadata"]["hub"] = {"video": "https://youtu.be/bundled"}
            item, _ = build.listing_item(d, "x", rec)
            self.assertEqual(item["video"], "https://youtu.be/bundled")
            # the default branch's front matter wins: a recording comes after publishing
            rec["source_metadata"] = {"hub": {"slug": "x", "video": "https://youtu.be/new"}}
            item, _ = build.listing_item(d, "x", rec)
            self.assertEqual(item["video"], "https://youtu.be/new")
            rec["source_metadata"] = {"hub": "not a map"}
            item, _ = build.listing_item(d, "x", rec)
            self.assertEqual(item["video"], "https://youtu.be/bundled")
        finally:
            shutil.rmtree(d)

    def test_listing_image(self):
        d = Path(tempfile.mkdtemp())
        try:
            (d / "preview.png").write_text("")
            rec = {"metadata": {"image": "missing.png"}, "serve_root": d, "entry": "index.html",
                   "url": None, "form": "published"}
            item, used = build.listing_item(d, "x", rec)
            self.assertIn("image", used)  # declared but not served: the preview fallback
            self.assertEqual(item["image"], "/x/preview.png")
            # the default branch's image, fetched when the served tree lacks it
            rec["metadata"] = {}
            rec["source_metadata"] = {"image": "./title.jpg"}
            asked = []
            item, used = build.listing_item(d, "x", rec,
                                            fetch=lambda rel: asked.append(rel) or True)
            self.assertEqual((item["image"], "image" in used, asked), ("/x/title.jpg", False, ["title.jpg"]))
            item, _ = build.listing_item(d, "x", rec, fetch=lambda rel: False)
            self.assertEqual(item["image"], "/x/preview.png")
            rec["source_metadata"] = {"image": "https://example.org/p.jpg"}
            item, _ = build.listing_item(d, "x", rec)
            self.assertEqual(item["image"], "https://example.org/p.jpg")
            rec["source_metadata"] = {"image": "../up.jpg"}
            item, _ = build.listing_item(d, "x", rec, fetch=lambda rel: True)
            self.assertEqual(item["image"], "/x/preview.png")
            rec["source_metadata"] = {"image": "title.jpg"}
            item, _ = build.listing_item(d, "x", rec, shared={"x/title.jpg": "/shared/h-title.jpg"})
            self.assertEqual(item["image"], "/shared/h-title.jpg")
        finally:
            shutil.rmtree(d)

    def test_source_image(self):
        root = Path(tempfile.mkdtemp())
        orig = build.download
        try:
            b = build.Builder.__new__(build.Builder)
            b.root, b.site = root, root / "_site"
            b.trees = build.Trees(root, no_remote=False)
            got = []
            build.download = lambda url: got.append(url) or b"img"
            ref = "a" * 40
            rec = {"repo": "o/talk-x", "source_ref": ref}
            self.assertTrue(b.source_image("x", rec, "media/p 1.jpg"))
            self.assertEqual(got, [f"https://raw.githubusercontent.com/o/talk-x/{ref}/media/p%201.jpg"])
            self.assertTrue(b.source_image("x", rec, "media/p 1.jpg"))  # cached
            self.assertEqual(len(got), 1)
            self.assertFalse(b.source_image("x", rec, "notes.txt"))
            self.assertFalse(b.source_image("x", {"repo": "o/r", "source_ref": None}, "p.jpg"))
            b.copy_source_images({"x": rec})
            self.assertEqual((root / "_site" / "x" / "media" / "p 1.jpg").read_bytes(), b"img")

            def fail(url):
                raise OSError("404")
            build.download = fail
            with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()):
                self.assertFalse(b.source_image("x", {"repo": "o/r", "source_ref": ref}, "q.jpg"))
            b.trees = build.Trees(root, no_remote=True)
            self.assertFalse(b.source_image("x", {"repo": "o/r", "source_ref": ref}, "r.jpg"))
        finally:
            build.download = orig
            shutil.rmtree(root)

    def test_rewrite_feed(self):
        root = Path(tempfile.mkdtemp())
        try:
            (root / "_site").mkdir()
            (root / "_quarto.yml").write_text("website:\n  site-url: https://s.org\n")
            feed = ("<rss><channel><item><title>A &amp; B</title><link>https://s.org/</link>"
                    "<guid isPermaLink=\"true\">https://s.org/</guid></item>"
                    "<item><title><![CDATA[C]]></title><link>https://s.org/</link>"
                    "<guid>https://s.org/</guid></item></channel></rss>")
            (root / "_site/index.xml").write_text(feed)
            items = [{"title": "A & B", "href": "/a/"}, {"title": "C", "href": "/c/"}]
            self.assertTrue(build.rewrite_feed(root, items))
            out = (root / "_site/index.xml").read_text()
            self.assertIn("<link>https://s.org/a/</link><guid isPermaLink=\"true\">"
                          "https://s.org/a/</guid>", out)
            self.assertIn("<link>https://s.org/c/</link><guid>https://s.org/c/</guid>", out)
            # a mismatch leaves the feed as rendered
            (root / "_site/index.xml").write_text(feed)
            self.assertFalse(build.rewrite_feed(root, list(reversed(items))))
            self.assertEqual((root / "_site/index.xml").read_text(), feed)
        finally:
            shutil.rmtree(root)

    def test_write_latest(self):
        root = Path(tempfile.mkdtemp())
        try:
            (root / "_site").mkdir()
            (root / "_quarto.yml").write_text("website:\n  site-url: https://s.org\n")
            out = root / "_site/latest.json"
            items = [
                {"title": "Old", "date": "2020-01-01", "event": "E", "href": "/old/"},
                {"title": "Year only", "date": "2026", "event": "E", "href": "/y/"},
                {"title": "No date", "event": "E", "href": "/n/"},
                {"title": "<em>A</em> &amp; `b`: *c*, x < y", "date": "2026-02-01",
                 "event": "R &amp; D", "href": "/a/"},
                {"title": "wombat::gg_x", "date": "2026-03-01", "kind": "Workshop",
                 "event": "W", "href": "/w/"},
                {"title": "Plain", "date": "2026-01-01", "href": "/p/"},
            ]
            self.assertEqual(build.write_latest(root, items), 4)
            self.assertEqual(json.loads(out.read_text()), {"version": 1, "items": [
                {"title": "wombat::gg_x", "subtitle": "Workshop at W", "date": "2026-03-01",
                 "href": "https://s.org/w/"},
                {"title": "A & b: c, x < y", "subtitle": "Talk at R & D", "date": "2026-02-01",
                 "href": "https://s.org/a/"},
                {"title": "Plain", "subtitle": "Talk", "date": "2026-01-01",
                 "href": "https://s.org/p/"},
                {"title": "Old", "subtitle": "Talk at E", "date": "2020-01-01",
                 "href": "https://s.org/old/"}]})
            self.assertEqual(build.write_latest(root, items * 3), build.MAX_LATEST)
            # nothing to list: no file
            self.assertEqual(build.write_latest(root, []), 0)
            self.assertFalse(out.exists())
        finally:
            shutil.rmtree(root)

    def test_fetch_url(self):
        old = os.environ.get("HUB_REPO_URL_BASE")
        os.environ["HUB_REPO_URL_BASE"] = "file:///tmp/repos/"
        try:
            self.assertEqual(build.fetch_url("https://github.com/o/n.git"),
                             "file:///tmp/repos/o/n.git")
            self.assertEqual(build.fetch_url("file:///x/o/n.git"), "file:///x/o/n.git")
        finally:
            if old is None:
                os.environ.pop("HUB_REPO_URL_BASE")
            else:
                os.environ["HUB_REPO_URL_BASE"] = old


class TestEngineBlock(unittest.TestCase):
    def test_environment(self):
        old = dict(os.environ)
        dropped = dict(QUARTO_PYTHON="/usr/bin/python3", GH_TOKEN="secret",
                       RETICULATE_PYTHON="x", GITHUB_TOKEN="secret", QUARTO_PROFILE="p",
                       GITHUB_ENV="/tmp/env", GITHUB_PATH="/tmp/path",
                       GITHUB_OUTPUT="/tmp/out", GITHUB_STEP_SUMMARY="/tmp/sum",
                       ACTIONS_RUNTIME_TOKEN="t", ACTIONS_ID_TOKEN_REQUEST_URL="u",
                       RUNNER_TEMP="/tmp/r", BASH_ENV="/tmp/b", NODE_OPTIONS="--x",
                       HUB_REPO_URL_BASE="file:///x", QUARTO_R="/usr/bin", R_HOME="/r")
        kept = dict(HOME="/home/x", LANG="C.UTF-8", LC_ALL="C.UTF-8", TZ="UTC",
                    TMPDIR="/tmp", TERM="xterm", USER="x", DENO_DIR="/d",
                    XDG_CACHE_HOME="/c", CI="true")
        os.environ.update(dropped)
        os.environ.update(kept)
        try:
            block = build.EngineBlock()
            try:
                env = block.env
                for k in dropped:
                    if k != "QUARTO_R":
                        self.assertNotIn(k, env)
                for k, v in kept.items():
                    self.assertEqual(env[k], v)
                extra = {k for k in set(env) - set(kept) - {"PATH", "QUARTO_R"}
                         if not k.startswith(("LC_", "XDG_"))}
                self.assertEqual(extra, set())
                self.assertEqual(env["QUARTO_R"], str(block.dir))
                self.assertTrue(env["PATH"].startswith(str(block.dir) + os.pathsep))
                for name in build.ENGINE_SHIMS:
                    r = subprocess.run([str(block.dir / name)], capture_output=True)
                    self.assertEqual(r.returncode, 1)
            finally:
                block.cleanup()
        finally:
            os.environ.clear()
            os.environ.update(old)


class TestTrees(unittest.TestCase):
    def test_fetch_cache_and_prune(self):
        t = Path(tempfile.mkdtemp(prefix="test-trees-"))
        try:
            (t / "src").mkdir()
            (t / "src/index.html").write_text("hi")
            [sha] = helpers.make_repo(t / "repo", [t / "src"])
            trees = build.Trees(t / "hub", no_remote=True)
            tree = trees.fetch((t / "repo").as_uri(), sha)
            self.assertEqual((tree / "index.html").read_text(), "hi")
            self.assertFalse((tree / ".git").exists())
            self.assertEqual(trees.info(sha)["committed"], "2026-01-15T10:00:00Z")
            # cached: no fetch needed even from a URL that doesn't exist
            self.assertEqual(trees.fetch("file:///nowhere/x.git", sha), tree)
            with self.assertRaisesRegex(build.DeckError, "no network"):
                trees.fetch("https://github.com/o/n.git", "1" * 40)
            with self.assertRaisesRegex(build.DeckError, "can't fetch"):
                trees.fetch((t / "repo").as_uri(), "2" * 40)
            trees.prune(set())
            self.assertEqual(list(trees.dir.iterdir()), [])
        finally:
            shutil.rmtree(t)


# ---------------------------------------------------------------------------
# integration


def add_code_chunk(src: Path):
    p = src / "index.qmd"
    p.write_text(p.read_text() + "\n## Code\n\n```{r}\n1 + 1\n```\n")


def entry_talk_qmd(src: Path):
    (src / "index.qmd").rename(src / "talk.qmd")


def entry_talk_html(dest: Path):
    (dest / "index.html").rename(dest / "talk.html")
    if (dest / "index_files").is_dir():
        (dest / "index_files").rename(dest / "talk_files")
        html_ = (dest / "talk.html").read_text()
        (dest / "talk.html").write_text(html_.replace("index_files/", "talk_files/"))


PRE_RENDER_MARK = Path(tempfile.gettempdir()) / f"hub-test-pre-render-{os.getpid()}"


def quarto_yaml_with_pre_render(src: Path):
    text = (src / "_quarto.yml").read_text()
    (src / "_quarto.yml").unlink()
    (src / "_quarto.yaml").write_text(
        text.replace("project:\n", "project:\n  pre-render: pre.ts\n", 1))
    (src / "pre.ts").write_text(f'Deno.writeTextFileSync("{PRE_RENDER_MARK}", "ran");\n')


def symlink_source(dest: Path):
    (dest / "_hub/source").rename(dest / "srcreal")
    os.symlink("../srcreal", dest / "_hub/source")


def change_widget_lib(src: Path):
    (src / "_freeze/site_libs/fakewidget-1.0.0/fake.js").write_text("window.other = 1;\n")


def add_raw_broken_link(src: Path):
    p = src / "index.qmd"
    p.write_text(p.read_text() + '\n## Link\n\n<a href="not-there.html">x</a>\n')


@unittest.skipUnless(HAVE_QUARTO, "quarto not installed")
class TestBuild(unittest.TestCase):
    """One build of a hub with a deck for every case."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = t = Path(tempfile.mkdtemp(prefix="test-build-"))
        pub = t / "pub"
        pub.mkdir()
        P = helpers.publish
        P("deck-a", pub / "a", t)
        P("deck-b", pub / "b", t, documents={"index.qmd": ("index.html", ["revealjs"]),
                                             "extra.qmd": ("extra.html", ["html"])})
        P("deck-frozen", pub / "frozen", t)
        P("deck-a", pub / "code", t, mutate_source=add_code_chunk)
        P("deck-a", pub / "files", t,
          mutate_published=lambda d: ((d / "data").mkdir(), (d / "data/extra.csv").write_text("1")))
        P("deck-a", pub / "link", t, mutate_source=add_raw_broken_link)
        P("deck-a", pub / "invalid", t, manifest_over={"schema": 2})
        P("deck-widget", pub / "widget", t)
        talk = dict(documents={"talk.qmd": ("talk.html", ["revealjs"])}, main="talk.qmd",
                    mutate_published=entry_talk_html)
        P("deck-a", pub / "entry", t, mutate_source=entry_talk_qmd, **talk)
        P("deck-a", pub / "entryfail", t,
          mutate_source=lambda s: (add_code_chunk(s), entry_talk_qmd(s)), **talk)
        P("deck-a", pub / "entrybad", t, mutate_source=entry_talk_qmd,
          manifest_over={"schema": 2}, **talk)
        P("deck-a", pub / "yamlcfg", t, mutate_source=quarto_yaml_with_pre_render)
        P("deck-a", pub / "nested", t, mutate_source=lambda s: (
            (s / "sub").mkdir(), (s / "sub/_quarto.yml").write_text("project:\n  type: default\n")))
        P("deck-a", pub / "symlinked", t, mutate_published=symlink_source)
        P("deck-widget", pub / "widget2", t, mutate_source=change_widget_lib)
        repos = t / "repos"
        R = helpers.make_repo
        shas = cls.shas = {
            "deck-a": R(repos / "owner/deck-a.git", [pub / "a"]),
            "deck-b": R(repos / "owner/deck-b.git", [pub / "b"]),
            "frozen": R(repos / "owner/frozen.git", [pub / "frozen"]),
            "code": R(repos / "owner/code.git", [pub / "code"]),
            "files": R(repos / "owner/files.git", [pub / "files"]),
            "link": R(repos / "owner/link.git", [pub / "link"]),
            "invalid": R(repos / "owner/invalid.git", [pub / "invalid"]),
            "widget": R(repos / "owner/widget.git", [pub / "widget"]),
            **{n: R(repos / f"owner/{n}.git", [pub / n])
               for n in ("entry", "entryfail", "entrybad", "yamlcfg", "nested", "symlinked")},
            "widget2": R(repos / "owner/widget2.git", [pub / "widget2"]),
            "xar": R(repos / "owner/xar.git", [helpers.DECKS / "xaringan",
                                               helpers.DECKS / "noentry"]),
        }
        u = lambda name: (repos / f"owner/{name}.git").as_uri()  # noqa: E731
        xa, noentry = shas["xar"]
        fm = {"ref": "1" * 40, "default_branch": "main", "source": "index.Rmd",
              "document": XARINGAN_FM, "project": None}
        D = helpers.deck_pins
        decks = {
            # target has a bundle, renders, passes checks (fetched through
            # HUB_REPO_URL_BASE from an https URL; a new deck, no pin yet)
            "deck-a": D("deck-a", "https://github.com/owner/deck-a.git", None,
                        shas["deck-a"][0], committed="2026-01-15T10:00:00Z"),
            "deck-b": D("deck-b", u("deck-b"), shas["deck-b"][0], shas["deck-b"][0]),
            "deck-frozen": D("deck-frozen", u("frozen"), None, shas["frozen"][0]),
            # a website talk with a frozen htmlwidget dependency in site_libs/
            "deck-widget": D("deck-widget", u("widget"), None, shas["widget"][0]),
            # the same widget library and version, different content: conflict
            "widget2": D("widget2", u("widget2"), None, shas["widget2"][0]),
            # the main document's output isn't index.html: rendered, as
            # published after a failed render, and with an invalid manifest
            "entry": D("entry", u("entry"), None, shas["entry"][0]),
            "entryfail": D("entryfail", u("entryfail"), None, shas["entryfail"][0]),
            "entrybad": D("entrybad", u("entrybad"), None, shas["entrybad"][0]),
            # config in _quarto.yaml, with a pre-render script that mustn't run
            "yamlcfg": D("yamlcfg", u("yamlcfg"), None, shas["yamlcfg"][0]),
            # a nested project / a symlinked _hub/source: as published
            "nested": D("nested", u("nested"), None, shas["nested"][0]),
            "symlinked": D("symlinked", u("symlinked"), None, shas["symlinked"][0]),
            # target has a bundle, fails to render / the file check / the link
            # check / has an invalid manifest: as published at target
            "code": D("code", u("code"), None, shas["code"][0]),
            "files": D("files", u("files"), None, shas["files"][0]),
            "link": D("link", u("link"), None, shas["link"][0]),
            "invalid": D("invalid", u("invalid"), None, shas["invalid"][0]),
            # target has no bundle: as published
            "xar": D("xar", u("xar"), xa, xa, frontmatter=fm),
            # target unfetchable, current servable: previous
            "prev": D("prev", u("xar"), xa, "f" * 40),
            # target and current unfetchable, a cached tree: cached
            "cached": D("cached", u("xar"), "d" * 40, "e" * 40),
            # nothing: placeholder
            "gone": D("gone", u("xar"), None, "b" * 40),
            # target has no entry page: previous
            "noentry": D("noentry", u("xar"), xa, noentry),
            # target null (branch missing): previous
            "nulltarget": D("nulltarget", u("xar"), xa, None,
                            target_error="branch gh-pages not found in owner/nulltarget"),
        }
        hub = cls.hub = helpers.make_hub(t / "hub")
        helpers.write_pins(hub / "pins.json", decks)
        # a redirect named like a deck: skipped, the deck wins
        (hub / "_quarto.yml").write_text((hub / "_quarto.yml").read_text().replace(
            "old-a: deck-a   # renamed", "old-a: deck-a   # renamed\n    Deck-B: deck-a"))
        # the cached tree of the commit last served for `cached`
        cache = hub / "_cache/trees"
        shutil.copytree(helpers.DECKS / "xaringan", cache / ("c" * 40))
        (cache / f"{'c' * 40}.json").write_text(json.dumps(
            {"committed": "2025-05-05T05:05:05Z", "url": u("xar")}))
        shutil.copytree(helpers.DECKS / "xaringan", cache / ("9" * 40))  # stale: pruned
        (cache / f"{'9' * 40}.json").write_text("{}")
        (hub / "_cache/served.json").write_text(json.dumps({"cached": "c" * 40,
                                                            "removed-deck": "9" * 40}))
        # leftovers of an earlier build, and a folder stage didn't make
        (hub / "stale").mkdir()
        (hub / "stale/.hub-staged").write_text("")
        (hub / "_freeze/stale").mkdir(parents=True)
        (hub / "keep").mkdir()
        (hub / "keep/notes.txt").write_text("not staged")
        (hub / "_freeze/site_libs/fakewidget-1.0.0").mkdir(parents=True)
        (hub / "_freeze/site_libs/fakewidget-1.0.0/fake.js").write_text("stale")
        assert not (hub / ".quarto").exists()
        cls.gh_out = t / "github_output"
        cls.result = run_build(hub, github_output=cls.gh_out,
                               env_extra={"HUB_REPO_URL_BASE": repos.as_uri()})
        cls.outcome = json.loads((hub / "outcome.json").read_text())
        cls.decks = cls.outcome["decks"]
        cls.site = hub / "_site"

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.assertEqual(self.result.returncode, 0, self.result.stderr[-6000:])

    # -- the cases table ------------------------------------------------------

    def test_case_bundle_renders(self):
        d = self.decks["deck-a"]
        sha = self.shas["deck-a"][0]
        self.assertEqual((d["form"], d["served"], d["target"], d["current"], d["bundle"],
                          d["fallback"], d["unservable"]),
                         ("rendered", sha, sha, None, True, None, None))
        self.assertEqual(d["quarto"], self.outcome["toolchain"]["quarto"])
        self.assertEqual(d["slug"], {"path": "deck-a", "declared": "deck-a",
                                     "mismatch": False, "reason": None})
        html = (self.site / "deck-a/index.html").read_text()
        self.assertIn("../site_libs/revealjs/", html)  # the shared site_libs
        self.assertIn("First slide", html)
        self.assertGreater(d["size"], 0)

    def test_case_no_bundle(self):
        d = self.decks["xar"]
        sha = self.shas["xar"][0]
        self.assertEqual((d["form"], d["served"], d["bundle"], d["fallback"], d["unservable"],
                          d["quarto"]), ("published", sha, False, None, None, None))
        self.assertTrue((self.site / "xar/index.html").is_file())
        self.assertEqual(d["broken_links"], ["xar/index.html -> missing.pdf"])
        self.assertEqual(d["slug"]["declared"], "xar")

    def test_case_bundle_fails_render(self):
        d = self.decks["code"]
        self.assertEqual((d["form"], d["served"], d["bundle"], d["unservable"]),
                         ("published", self.shas["code"][0], True, None))
        self.assertEqual(d["fallback"], "frozen results missing or out of date for code/index.qmd")
        self.assertEqual(d["quarto"], "1.9.0")  # the manifest's
        self.assertFalse((self.hub / "code").exists())
        self.assertFalse((self.hub / "_freeze/code").exists())
        # the author's render, without _hub/ or .nojekyll
        self.assertTrue((self.site / "code/index_files/libs/revealjs").is_dir())
        self.assertFalse((self.site / "code/_hub").exists())
        self.assertFalse((self.site / "code/.nojekyll").exists())

    def test_case_bundle_fails_file_check(self):
        d = self.decks["files"]
        self.assertEqual((d["form"], d["served"]), ("published", self.shas["files"][0]))
        self.assertIn("missing from the hub's render: data/extra.csv", d["fallback"])
        self.assertTrue((self.site / "files/data/extra.csv").is_file())

    def test_case_bundle_fails_link_check(self):
        d = self.decks["link"]
        self.assertEqual(d["form"], "published")
        self.assertIn("broken links", d["fallback"])
        self.assertIn("not-there.html", d["fallback"])

    def test_case_invalid_manifest(self):
        d = self.decks["invalid"]
        self.assertEqual((d["form"], d["served"], d["bundle"]),
                         ("published", self.shas["invalid"][0], True))
        self.assertEqual(d["fallback"], "invalid manifest: schema 2, expected 1")
        self.assertFalse((self.hub / "invalid").exists())

    def test_case_target_unfetchable_previous(self):
        d = self.decks["prev"]
        self.assertEqual((d["form"], d["served"], d["target"]),
                         ("published", self.shas["xar"][0], "f" * 40))
        self.assertEqual(d["unservable"]["served_from"], "previous")
        self.assertIn("can't fetch", d["unservable"]["reason"])

    def test_case_previous_unfetchable_cached(self):
        d = self.decks["cached"]
        self.assertEqual((d["form"], d["served"]), ("published", "c" * 40))
        self.assertEqual(d["unservable"]["served_from"], "cached")
        self.assertTrue((self.site / "cached/index.html").is_file())

    def test_case_nothing_placeholder(self):
        d = self.decks["gone"]
        self.assertEqual((d["form"], d["served"], d["fallback"], d["bundle"]),
                         ("placeholder", None, None, False))
        self.assertEqual(d["unservable"]["served_from"], "placeholder")
        page = (self.site / "gone/index.html").read_text()
        self.assertIn("Temporarily unavailable", page)

    def test_case_no_entry_page_previous(self):
        d = self.decks["noentry"]
        self.assertEqual((d["form"], d["served"]), ("published", self.shas["xar"][0]))
        self.assertEqual(d["unservable"]["served_from"], "previous")
        self.assertIn("no entry page index.html", d["unservable"]["reason"])

    def test_case_target_null_previous(self):
        d = self.decks["nulltarget"]
        self.assertEqual((d["served"], d["target"]), (self.shas["xar"][0], None))
        self.assertEqual(d["unservable"], {"reason": "branch gh-pages not found in "
                                           "owner/nulltarget", "served_from": "previous"})

    def test_unfetchable_count_and_outputs(self):
        # targets of prev, cached and gone can't be fetched: three, still deployable
        self.assertEqual(self.outcome["unfetchable"], 3)
        self.assertTrue(self.outcome["deploy_ok"])
        self.assertIsNone(self.outcome["fatal"])
        self.assertEqual(gh_output(self.gh_out), {"deploy_ok": "true", "fatal": "false"})
        self.assertGreater(self.outcome["size"], 0)

    # -- staging, sharing, rendering ---------------------------------------------

    def test_staged_folders(self):
        hub = self.hub
        self.assertFalse((hub / "stale").exists())
        self.assertFalse((hub / "_freeze/stale").exists())
        self.assertTrue((hub / "keep/notes.txt").is_file())
        for slug in ("deck-a", "deck-b", "deck-frozen"):
            self.assertTrue((hub / slug / ".hub-staged").is_file(), slug)
        meta = yaml.safe_load((hub / "deck-a/_metadata.yml").read_text())
        self.assertEqual(meta["hub"]["slug"], "deck-a")
        self.assertEqual(meta["hub"]["commit"], self.shas["deck-a"][0])
        self.assertEqual(meta["hub"]["canonical"], "https://slides.example.org/deck-a/")
        self.assertEqual(meta["hub"]["published"], "2026-01-15T10:00:00Z")
        self.assertFalse((hub / "deck-a/README.md").exists())
        self.assertTrue((hub / "_published/deck-a/_hub/manifest.json").is_file())

    def test_frozen_deck(self):
        d = self.decks["deck-frozen"]
        self.assertEqual(d["form"], "rendered", d["fallback"])
        self.assertFalse(d["listed"])
        html = (self.site / "deck-frozen/index.html").read_text()
        self.assertIn("The mean is 5", html)
        self.assertIn("../site_libs/", html)  # embed-resources turned off
        self.assertLess(len(html), 500_000)
        meta = yaml.safe_load((self.hub / "deck-frozen/_metadata.yml").read_text())
        self.assertIs(meta["draft"], True)

    def test_entry_is_main_output(self):
        d = self.decks["entry"]
        self.assertEqual((d["form"], d["fallback"]), ("rendered", None))
        self.assertTrue((self.site / "entry/talk.html").is_file())
        index = (self.site / "entry/index.html").read_text()
        self.assertIn('content="0; url=talk.html"', index)
        d = self.decks["entryfail"]
        self.assertEqual(d["form"], "published")
        self.assertIn('url=talk.html"', (self.site / "entryfail/index.html").read_text())
        d = self.decks["entrybad"]
        self.assertEqual((d["form"], d["served"]), ("published", self.shas["entrybad"][0]))
        self.assertIn("invalid manifest", d["fallback"])
        self.assertIn('url=talk.html"', (self.site / "entrybad/index.html").read_text())
        # a published index.html wins
        self.assertNotIn("Redirecting", (self.site / "code/index.html").read_text())

    def test_quarto_yaml_config(self):
        d = self.decks["yamlcfg"]
        self.assertEqual((d["form"], d["fallback"]), ("rendered", None))
        self.assertFalse(PRE_RENDER_MARK.exists())
        self.assertFalse((self.hub / "yamlcfg/_quarto.yaml").exists())

    def test_nested_project_and_symlinked_source(self):
        d = self.decks["nested"]
        self.assertEqual((d["form"], d["fallback"]),
                         ("published", "nested Quarto project: _hub/source/sub/_quarto.yml"))
        d = self.decks["symlinked"]
        self.assertEqual((d["form"], d["fallback"]),
                         ("published", "symlink in bundle: _hub/source"))
        self.assertFalse((self.hub / "symlinked").exists())

    def test_widget_site_libs(self):
        d = self.decks["deck-widget"]
        self.assertEqual(d["form"], "rendered", d["fallback"])
        html = (self.site / "deck-widget/index.html").read_text()
        self.assertIn('src="../site_libs/fakewidget-1.0.0/fake.js"', html)
        self.assertIn('href="../site_libs/fakewidget-1.0.0/fake.css"', html)
        self.assertIn("fake widget output", html)
        self.assertEqual((self.site / "site_libs/fakewidget-1.0.0/fake.js").read_text(),
                         "window.fakeWidget = true;\n")
        self.assertTrue((self.hub / "_freeze/site_libs/fakewidget-1.0.0/fake.js").is_file())
        self.assertFalse((self.hub / "_freeze/deck-widget/site_libs").exists())

    def test_widget_site_libs_conflict(self):
        d = self.decks["widget2"]
        self.assertEqual((d["form"], d["served"], d["fallback"]),
                         ("published", self.shas["widget2"][0],
                          "site_libs conflict: fakewidget-1.0.0"))
        self.assertFalse((self.hub / "widget2").exists())
        self.assertFalse((self.hub / "_freeze/widget2").exists())

    def test_resources_and_extra_document(self):
        self.assertTrue((self.site / "deck-a/extra/particles.html").is_file())
        b = self.decks["deck-b"]
        self.assertEqual(b["form"], "rendered", b["fallback"])
        self.assertTrue((self.site / "deck-b/extra.html").is_file())

    def test_shared_images(self):
        mapping = json.loads((self.hub / "_data/shared-media.json").read_text())
        self.assertIn("deck-a/backgrounds/bg.png", mapping)
        self.assertEqual(mapping["deck-a/backgrounds/bg.png"], mapping["deck-b/bg.png"])
        shared = mapping["deck-b/bg.png"]
        self.assertRegex(shared, r"^/shared/[0-9a-f]{12}-bg\.png$")
        self.assertTrue((self.hub / shared.lstrip("/")).is_file())
        self.assertTrue((self.site / shared.lstrip("/")).is_file())
        self.assertFalse((self.site / "deck-a/backgrounds/bg.png").exists())
        self.assertIn("../shared/", (self.site / "deck-a/index.html").read_text())

    def test_slug_mismatch(self):
        s = self.decks["deck-b"]["slug"]
        self.assertEqual((s["declared"], s["mismatch"]), ("deck-bee", True))
        self.assertIn("unknown key(s) under hub: colour", self.result.stderr)

    # -- listing, hub pages, redirects, cache -------------------------------------

    def test_listing(self):
        items = yaml.safe_load((self.hub / "_data/talks.yml").read_text())
        by = {i["href"]: i for i in items}
        self.assertNotIn("/deck-frozen/", by)  # listed: false
        dates = [i.get("date", "") for i in items]
        self.assertEqual(dates, sorted(dates, reverse=True))
        self.assertNotIn("date", by["/gone/"])  # no value: left out
        a = by["/deck-a/"]
        # preview.png is in every copy of deck-a: the listing points at /shared/
        self.assertRegex(a["image"], r"^/shared/[0-9a-f]{12}-preview\.png$")
        self.assertEqual(a, {
            "title": "Deck A: semantic vectors",
            "author": ["Ada Lovelace", "Charles Babbage"], "date": "2026-07-09", "year": 2026,
            "event": "useR! 2026", "location": "Warsaw, Poland", "kind": "Contributed talk",
            "description": "The first fixture deck.", "categories": ["testing", "decks"],
            "image": a["image"], "href": "/deck-a/", "path": "/deck-a/",
            "links": [{"text": "Video", "href": "https://example.org/video", "icon": "play-btn"},
                      {"text": "Handout", "href": "/deck-a/extra/particles.html"}],
            "source": "https://github.com/owner/deck-a", "published": "2026-01-15T10:00:00Z",
            "form": "rendered"})
        x = by["/xar/"]
        self.assertEqual((x["title"], x["date"], x["author"], x["form"]),
                         ("My talk from main", "2019-07-10", ["Someone Else"], "published"))
        p = by["/prev/"]  # no front matter: fallbacks
        self.assertEqual(p["title"], "My xaringan talk")
        self.assertEqual(self.decks["prev"]["listing_fallbacks"],
                         ["title", "date", "image", "author"])
        self.assertEqual(by["/deck-b/"]["title"], "Deck B")
        self.assertEqual(by["/deck-b/"]["date"], "2026-07-09")  # manifest's rendered date
        self.assertIn("date", self.decks["deck-b"]["listing_fallbacks"])
        self.assertEqual(by["/gone/"]["form"], "placeholder")
        self.assertTrue((self.site / "index.html").is_file())

    def test_feed(self):
        feed = self.site / "index.xml"
        self.assertTrue(feed.is_file())
        text = feed.read_text()
        self.assertIn("<link>https://slides.example.org/xar/</link>", text)
        self.assertIn("<link>https://slides.example.org/deck-a/</link>", text)

    def test_latest(self):
        items = json.loads((self.site / "latest.json").read_text())["items"]
        hrefs = [i["href"] for i in items]
        self.assertIn("https://slides.example.org/deck-a/", hrefs)
        self.assertNotIn("https://slides.example.org/deck-frozen/", hrefs)  # listed: false
        self.assertNotIn("https://slides.example.org/gone/", hrefs)  # no date

    def test_redirects_and_cname(self):
        page = (self.site / "old-a/index.html").read_text()
        self.assertIn('content="0; url=../deck-a/"', page)
        self.assertIn('<link rel="canonical" href="https://slides.example.org/deck-a/">', page)
        self.assertTrue((self.site / "CNAME").is_file())
        self.assertFalse((self.site / "Deck-B").exists())
        self.assertNotIn("Redirecting", (self.site / "deck-b/index.html").read_text())
        self.assertEqual(self.outcome["warnings"],
                         ["invalid redirect, skipped: Deck-B is a current deck's slug"])

    def test_analytics(self):
        """Hub pages, rendered and as-published decks and placeholders carry the
        snippet once; redirects and libraries don't."""
        count = lambda rel: (self.site / rel).read_text(  # noqa: E731
            errors="replace").count(build.ANALYTICS_MARKER)
        for rel in ("index.html", "404.html", "deck-a/index.html", "deck-b/extra.html",
                    "xar/index.html", "cached/index.html", "gone/index.html",
                    "entry/talk.html"):
            self.assertEqual(count(rel), 1, rel)
        self.assertIn("https://track.example.org/js/pa-test.js",
                      (self.site / "deck-a/index.html").read_text())
        for rel in ("old-a/index.html", "entry/index.html"):
            self.assertEqual(count(rel), 0, rel)
        libs = [p for p in (self.site / "site_libs").rglob("*.htm*")
                if build.ANALYTICS_MARKER in p.read_text(errors="replace")]
        self.assertEqual(libs, [])

    def test_cache(self):
        served = json.loads((self.hub / "_cache/served.json").read_text())
        self.assertEqual(served["cached"], "c" * 40)
        self.assertEqual(served["deck-a"], self.shas["deck-a"][0])
        self.assertNotIn("gone", served)
        self.assertNotIn("removed-deck", served)
        trees = self.hub / "_cache/trees"
        self.assertTrue((trees / self.shas["deck-a"][0]).is_dir())
        self.assertTrue((trees / f"{self.shas['deck-a'][0]}.json").is_file())
        self.assertFalse((trees / ("9" * 40)).exists())

    def test_z_only(self):
        """--only rebuilds one deck and leaves the rest of _site/ alone."""
        r = run_build(self.hub, "--only", "xar")
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        o = json.loads((self.hub / "outcome.json").read_text())
        self.assertEqual(list(o["decks"]), ["xar"])
        self.assertTrue((self.site / "deck-a/index.html").is_file())
        self.assertTrue((self.site / "xar/index.html").is_file())
        items = yaml.safe_load((self.hub / "_data/talks.yml").read_text())
        self.assertIn("/deck-a/", [i["href"] for i in items])
        self.assertEqual([i["href"] for i in items].count("/xar/"), 1)


@unittest.skipUnless(HAVE_QUARTO, "quarto not installed")
class TestUnfetchable(unittest.TestCase):
    def test_more_than_three_unfetchable_is_not_deployable(self):
        t = Path(tempfile.mkdtemp(prefix="test-unfetchable-"))
        try:
            hub = helpers.make_hub(t / "hub")
            (hub / "_quarto.yml").write_text(
                (hub / "_quarto.yml").read_text().replace("old-a: deck-a", "old-a: d1"))
            url = (t / "nowhere.git").as_uri()
            helpers.write_pins(hub / "pins.json", {
                f"d{i}": helpers.deck_pins(f"d{i}", url, None, f"{i}" * 40) for i in range(1, 5)})
            out = t / "github_output"
            r = run_build(hub, github_output=out)
            self.assertEqual(r.returncode, 0, r.stderr[-3000:])
            o = json.loads((hub / "outcome.json").read_text())
            self.assertEqual(o["unfetchable"], 4)
            self.assertFalse(o["deploy_ok"])
            self.assertIsNone(o["fatal"])
            self.assertEqual({d["form"] for d in o["decks"].values()}, {"placeholder"})
            self.assertEqual(gh_output(out), {"deploy_ok": "false", "fatal": "false"})
        finally:
            shutil.rmtree(t, ignore_errors=True)


class TestFetchOnly(unittest.TestCase):
    """contracts.md: `build.py --fetch-only` fetches targets and current pins
    into _cache/trees/, writes nothing else and starts no Quarto."""

    def test_fetch_only_then_build_from_cache(self):
        t = Path(tempfile.mkdtemp(prefix="test-fetch-only-"))
        try:
            pages = []
            for i in (1, 2):
                d = t / f"pub{i}"
                d.mkdir()
                (d / "index.html").write_text(f"<title>v{i}</title><p>v{i}</p>")
                pages.append(d)
            old, new = helpers.make_repo(t / "repos/x.git", pages)
            hub = helpers.make_hub(t / "hub")
            (hub / "_quarto.yml").write_text(
                (hub / "_quarto.yml").read_text().replace("old-a: deck-a", "old-a: x"))
            helpers.write_pins(hub / "pins.json", {
                "x": helpers.deck_pins("x", (t / "repos/x.git").as_uri(), old, new),
                "gone": helpers.deck_pins("gone", (t / "nowhere.git").as_uri(), None, "1" * 40)})
            before = sorted(p.relative_to(hub).as_posix() for p in hub.rglob("*"))
            # a `quarto` that records being started
            shim = t / "bin"
            shim.mkdir()
            (shim / "quarto").write_text(f"#!/bin/sh\ntouch {t}/QUARTO_RAN\nexit 1\n")
            (shim / "quarto").chmod(0o755)
            r = run_build(hub, "--fetch-only",
                          env_extra={"PATH": f"{shim}{os.pathsep}{os.environ['PATH']}"})
            self.assertEqual(r.returncode, 0, r.stderr[-3000:])
            self.assertFalse((t / "QUARTO_RAN").exists())
            self.assertIn("2 tree(s) in _cache/trees/, 1 not fetched", r.stderr)
            trees = hub / "_cache/trees"
            self.assertEqual(sorted(p.name for p in trees.iterdir()),
                             sorted([old, new, old + ".json", new + ".json"]))
            after = sorted(p.relative_to(hub).as_posix() for p in hub.rglob("*")
                           if "_cache" not in p.relative_to(hub).parts)
            self.assertEqual(after, before)
            # the build then needs no network: the repository is gone
            shutil.rmtree(t / "repos")
            if not HAVE_QUARTO:
                return
            r = run_build(hub)
            self.assertEqual(r.returncode, 0, r.stderr[-3000:])
            o = json.loads((hub / "outcome.json").read_text())
            self.assertEqual((o["decks"]["x"]["form"], o["decks"]["x"]["served"]),
                             ("published", new))
            self.assertIn("v2", (hub / "_site/x/index.html").read_text())
        finally:
            shutil.rmtree(t, ignore_errors=True)

    def test_fetch_only_needs_pins(self):
        t = Path(tempfile.mkdtemp(prefix="test-fetch-only-"))
        try:
            r = subprocess.run([sys.executable, BUILD, "--fetch-only"], cwd=t,
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 1)
            self.assertEqual(list(t.iterdir()), [])
        finally:
            shutil.rmtree(t, ignore_errors=True)


@unittest.skipUnless(HAVE_QUARTO, "quarto not installed")
class TestColdExtensionFormat(unittest.TestCase):
    """contracts.md, "Render order": on a cold .quarto/, a deck whose format
    comes from its own extension renders as the first deck."""

    def test_extension_format_from_fresh_copy(self):
        t = Path(tempfile.mkdtemp(prefix="test-cold-"))
        try:
            helpers.publish("deck-ext", t / "pub", t,
                            documents={"index.qmd": ("index.html", ["letterbox-revealjs"])})
            [sha] = helpers.make_repo(t / "repos/ext.git", [t / "pub"])
            hub = helpers.make_hub(t / "hub")
            (hub / "_quarto.yml").write_text(
                (hub / "_quarto.yml").read_text().replace("old-a: deck-a", "old-a: deck-ext"))
            self.assertFalse((hub / ".quarto").exists())
            helpers.write_pins(hub / "pins.json", {"deck-ext": helpers.deck_pins(
                "deck-ext", (t / "repos/ext.git").as_uri(), None, sha)})
            r = run_build(hub)
            self.assertEqual(r.returncode, 0, r.stderr[-3000:])
            d = json.loads((hub / "outcome.json").read_text())["decks"]["deck-ext"]
            self.assertEqual((d["form"], d["fallback"]), ("rendered", None))
            html = (hub / "_site/deck-ext/index.html").read_text()
            self.assertIn("From an extension", html)
            self.assertIn("reveal", html)
        finally:
            shutil.rmtree(t, ignore_errors=True)


@unittest.skipUnless(HAVE_QUARTO, "quarto not installed")
class TestFatal(unittest.TestCase):
    def test_canary_that_renders_is_fatal(self):
        t = Path(tempfile.mkdtemp(prefix="test-fatal-"))
        try:
            hub = helpers.make_hub(t / "hub")
            (hub / "_canary/r.qmd").write_text("---\ntitle: not a canary\n---\n\nNo code.\n")
            (hub / "_quarto.yml").write_text(
                (hub / "_quarto.yml").read_text().replace("redirects:\n    old-a: deck-a",
                                                          "redirects: {}"))
            helpers.write_pins(hub / "pins.json", {})
            (hub / "keep").mkdir()
            (hub / "keep/.hub-staged").write_text("")
            out = t / "github_output"
            r = run_build(hub, github_output=out)
            self.assertNotEqual(r.returncode, 0)
            o = json.loads((hub / "outcome.json").read_text())
            self.assertIn("canary", o["fatal"])
            self.assertEqual(o["decks"], {})
            self.assertFalse(o["deploy_ok"])
            self.assertEqual(gh_output(out), {"deploy_ok": "false", "fatal": "true"})
            self.assertTrue((hub / "keep").exists())  # nothing was touched
        finally:
            shutil.rmtree(t, ignore_errors=True)

    def test_stale_redirect_is_skipped_and_bad_pins_are_fatal(self):
        t = Path(tempfile.mkdtemp(prefix="test-fatal-"))
        try:
            hub = helpers.make_hub(t / "hub")
            helpers.write_pins(hub / "pins.json", {})  # old-a points at no deck
            out = t / "github_output"
            r = run_build(hub, github_output=out)
            self.assertEqual(r.returncode, 0, r.stderr[-3000:])
            self.assertIn("old-a: deck-a isn't a current deck", r.stderr)
            o = json.loads((hub / "outcome.json").read_text())
            self.assertEqual((o["fatal"], o["deploy_ok"]), (None, True))
            self.assertEqual(o["warnings"],
                             ["invalid redirect, skipped: old-a: deck-a isn't a current deck"])
            self.assertEqual(gh_output(out), {"deploy_ok": "true", "fatal": "false"})
            self.assertFalse((hub / "_site/old-a").exists())
            self.assertTrue((hub / "_site/index.html").is_file())
            (hub / "pins.json").write_text("not json")
            r = run_build(hub)
            self.assertEqual(r.returncode, 1)
            self.assertIn("can't read", json.loads((hub / "outcome.json").read_text())["fatal"])
        finally:
            shutil.rmtree(t, ignore_errors=True)

    def test_fixture_canaries_fail(self):
        """Each fixture canary fails under the block (R installed or not)."""
        block = build.EngineBlock()
        try:
            q = build.Quarto(helpers.FIXTURES / "hub", block)
            self.assertIsNone(build.run_canaries(helpers.FIXTURES / "hub", q))
        finally:
            block.cleanup()

    def test_canary_failing_for_another_reason_is_fatal(self):
        t = Path(tempfile.mkdtemp(prefix="test-canary-"))
        block = build.EngineBlock()
        try:
            shutil.copytree(helpers.FIXTURES / "hub/_canary", t / "_canary")
            (t / "_canary/py.qmd").write_text("---\ntitle: broken\nformat: [\n---\n")
            q = build.Quarto(t, block)
            msg = build.run_canaries(t, q)
            self.assertIn("_canary/py.qmd failed, but not because of the engine block", msg)
        finally:
            block.cleanup()
            shutil.rmtree(t, ignore_errors=True)

    def test_real_canaries_fail(self):
        if not (helpers.REPO_ROOT / "_canary").is_dir():
            self.skipTest("the hub's _canary/ isn't in this tree")
        block = build.EngineBlock()
        try:
            q = build.Quarto(helpers.REPO_ROOT, block)
            self.assertIsNone(build.run_canaries(helpers.REPO_ROOT, q))
        finally:
            block.cleanup()


if __name__ == "__main__":
    unittest.main()
