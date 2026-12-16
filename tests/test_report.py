"""Tests for scripts/report.py. GitHub is a fake behind report.gh."""

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import report  # noqa: E402

MB = 1024 * 1024


def sha(n):
    return f"{n:040x}"


class FakeGitHub:
    def __init__(self):
        self.issues = []      # dicts: number, state, title, body, labels, (pull_request)
        self.labels = set()
        self.comments = []
        self.writes = []
        self.fail_list = False
        self.fail_write = False

    def add(self, label, slug, state="open", body_prefix="", pr=False,
            author="github-actions[bot]"):
        n = len(self.issues) + 1
        item = {"number": n, "state": state, "title": f"issue {n}",
                "body": body_prefix + report.marker(label, slug), "labels": [label],
                "user": {"login": author}}
        if pr:
            item["pull_request"] = {}
        self.issues.append(item)
        return n

    def __call__(self, args, input=None):
        assert args[0] == "api"
        method, path = args[2], args[3]
        data = json.loads(input) if input else None
        if method != "GET":
            if self.fail_write:
                raise report.GhError(args, 1, "HTTP 500")
            self.writes.append((method, path, data))
        if method == "GET" and "/issues?" in path:
            if self.fail_list:
                raise report.GhError(args, 1, "HTTP 500")
            return json.dumps([self.issues])
        if method == "GET" and "/labels/" in path:
            name = path.rsplit("/", 1)[1]
            if name not in self.labels:
                raise report.GhError(args, 1, "gh: Not Found (HTTP 404)")
            return json.dumps({"name": name})
        if method == "POST" and path.endswith("/labels"):
            self.labels.add(data["name"])
            return json.dumps(data)
        if method == "POST" and path.endswith("/issues"):
            n = len(self.issues) + 1
            self.issues.append({"number": n, "state": "open",
                                "user": {"login": "github-actions[bot]"}, **data})
            return json.dumps({"number": n})
        if method == "POST" and path.endswith("/comments"):
            self.comments.append((int(path.split("/")[-2]), data["body"]))
            return "{}"
        if method == "PATCH":
            n = int(path.rsplit("/", 1)[1])
            self.issues[n - 1].update(data)
            return "{}"
        raise AssertionError(f"unexpected call {args}")


def deck(form="rendered", served=sha(1), target=sha(1), current=sha(1), bundle=True,
         fallback=None, unservable=None, mismatch=False, declared="d", size=10 * MB,
         listed=True, fallbacks=()):
    return {"form": form, "served": served, "current": current, "target": target,
            "bundle": bundle, "fallback": fallback, "unservable": unservable,
            "slug": {"path": "x", "declared": declared, "mismatch": mismatch,
                     "reason": "declares y, served at x" if mismatch else None},
            "listed": listed, "size": size, "quarto": "1.10.18",
            "listing_fallbacks": list(fallbacks), "broken_links": []}


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.gh = FakeGitHub()
        p = mock.patch.object(report, "gh", self.gh)
        p.start()
        self.addCleanup(p.stop)
        env = mock.patch.dict(os.environ, {})
        env.start()
        self.addCleanup(env.stop)
        for k in ("GITHUB_STEP_SUMMARY", "GITHUB_RUN_ID", "GITHUB_REPOSITORY",
                  "GITHUB_RUN_NUMBER"):
            os.environ.pop(k, None)
        self.summary = self.dir / "summary.md"
        os.environ["GITHUB_STEP_SUMMARY"] = str(self.summary)

    def run_report(self, decks=None, *, fatal=None, deploy_ok=True, size=None, pins=True,
                   outcome=None, dry_run=False, repo="me/slides"):
        decks = decks or {}
        o = outcome if outcome is not None else {
            "toolchain": {"quarto": "1.10.18", "pandoc": "3.8"}, "run_url": "https://run/1",
            "fatal": fatal, "built_at": "2026-12-16T10:00:00Z", "deploy_ok": deploy_ok,
            "unfetchable": 0, "size": size if size is not None else sum(
                d["size"] for d in decks.values()), "decks": decks}
        op = self.dir / "outcome.json"
        if o is False:
            op.unlink(missing_ok=True)
        else:
            op.write_text(json.dumps(o) if isinstance(o, dict) else o)
        pp = self.dir / "pins.json"
        if pins:
            pin_decks = pins if isinstance(pins, dict) else {
                s: {"repo": f"me/talk-{s}"} for s in decks}
            pp.write_text(json.dumps({"base": None, "changed": True, "decks": pin_decks}))
        else:
            pp.unlink(missing_ok=True)
        args = ["--outcome", str(op), "--pins", str(pp), "--repo", repo]
        if dry_run:
            args.append("--dry-run")
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = report.main(args)
        self.err = err.getvalue()
        return code

    def open_issues(self):
        return {(m.group(1), m.group(2)) for i in self.gh.issues if i["state"] == "open"
                for m in [report.MARKER_RE.search(i["body"])]}

    # -- each label

    def test_as_published(self):
        code = self.run_report({"a": deck(form="published", fallback="broken links: x")})
        self.assertEqual(code, 0)
        self.assertEqual(self.open_issues(), {("as-published", "a")})
        issue = self.gh.issues[0]
        self.assertEqual(issue["labels"], ["as-published"])
        self.assertIn("broken links: x", issue["body"])
        self.assertTrue(issue["body"].endswith("<!-- slides-hub: as-published a -->"))
        self.assertIn("as-published", self.gh.labels)
        # no bundle: no issue, even if somehow a fallback is set
        self.gh.issues.clear()
        self.run_report({"a": deck(form="published", bundle=False, fallback=None)})
        self.assertEqual(self.gh.issues, [])

    def test_unservable_and_slug(self):
        self.run_report({
            "u": deck(form="published", unservable={"reason": "can't fetch",
                                                    "served_from": "previous"}),
            "s": deck(mismatch=True, declared="y")})
        self.assertEqual(self.open_issues(), {("unservable", "u"), ("slug", "s")})
        body = next(i["body"] for i in self.gh.issues if "unservable u" in i["body"])
        self.assertIn("the previous pin", body)
        self.assertIn("me/talk-u", body)

    def test_label_not_recreated(self):
        self.gh.labels.add("slug")
        self.run_report({"s": deck(mismatch=True)})
        self.assertFalse([w for w in self.gh.writes if w[1].endswith("/labels")])

    # -- lifecycle

    def test_updates_newest_open(self):
        self.gh.add("slug", "s", state="closed")
        n = self.gh.add("slug", "s")
        self.run_report({"s": deck(mismatch=True)})
        self.assertEqual(len(self.gh.issues), 2)
        self.assertEqual([w[1] for w in self.gh.writes], [f"repos/me/slides/issues/{n}"])

    def test_recurrence_gets_fresh_issue(self):
        self.gh.add("unservable", "u", state="closed")
        self.run_report({"u": deck(unservable={"reason": "x", "served_from": "placeholder"})})
        self.assertEqual(len(self.gh.issues), 2)
        self.assertEqual(self.gh.issues[1]["state"], "open")

    def test_closes_when_resolved(self):
        a = self.gh.add("as-published", "a")
        u = self.gh.add("unservable", "u")
        s = self.gh.add("slug", "s")
        self.run_report({"a": deck(), "u": deck(), "s": deck()})
        self.assertEqual(self.open_issues(), set())
        self.assertEqual({n for n, _ in self.gh.comments}, {a, u, s})
        texts = dict(self.gh.comments)
        self.assertIn("hub-rendered again", texts[a])
        self.assertIn("https://run/1", texts[a])
        self.assertIn("served at its target", texts[u])

    def test_as_published_closes_without_bundle(self):
        a = self.gh.add("as-published", "a")
        self.run_report({"a": deck(form="published", bundle=False)})
        self.assertIn("has no bundle", dict(self.gh.comments)[a])

    def test_deck_gone(self):
        n = self.gh.add("slug", "gone")
        self.run_report({"a": deck()})
        self.assertIn("no longer a deck", dict(self.gh.comments)[n])

    def test_deck_not_built_this_run_left_alone(self):
        self.gh.add("slug", "other")
        self.run_report({"a": deck()}, pins={"a": {}, "other": {}})
        self.assertEqual(self.open_issues(), {("slug", "other")})

    def test_pull_requests_and_quoted_markers(self):
        self.gh.add("slug", "s", pr=True)
        self.gh.add("slug", "t", body_prefix="quoted <!-- slides-hub: slug s -->\n")
        self.run_report({"s": deck(mismatch=True), "t": deck(mismatch=True)})
        # the PR doesn't count, so s gets a new issue; t's marker is its last one
        self.assertEqual(len(self.gh.issues), 3)
        self.assertEqual(self.open_issues(), {("slug", "s"), ("slug", "t")})

    def test_issue_by_someone_else_is_not_ours(self):
        # someone copies the marker into their own issue: neither updated nor
        # closed; the hub opens its own
        self.gh.add("slug", "s", author="mallory")
        self.gh.add("slug", "t", author="mallory")
        self.run_report({"s": deck(mismatch=True), "t": deck()})
        self.assertEqual(self.gh.issues[1]["state"], "open")      # t: not closed
        self.assertEqual(len(self.gh.issues), 3)                  # s: a new issue
        self.assertEqual(self.gh.issues[2]["user"]["login"], "github-actions[bot]")
        self.assertFalse([w for w in self.gh.writes if w[1].endswith(("/1", "/2"))
                          or "/1/" in w[1] or "/2/" in w[1]])

    def test_size_thresholds(self):
        self.run_report({"a": deck(size=950 * MB)})
        self.assertIn(("size", None), self.open_issues())
        self.assertTrue(self.gh.issues[0]["body"].endswith("<!-- slides-hub: size -->"))
        writes = len(self.gh.writes)
        self.run_report({"a": deck(size=870 * MB)})  # between: left open, not updated
        self.assertIn(("size", None), self.open_issues())
        self.assertEqual(len(self.gh.writes), writes)
        self.run_report({"a": deck(size=840 * MB)})
        self.assertNotIn(("size", None), self.open_issues())
        self.assertIn("over 800 MB", self.summary.read_text())

    # -- exits and modes

    def test_fatal_leaves_issues(self):
        self.gh.add("slug", "s")
        self.assertEqual(self.run_report({}, fatal="a canary ran code"), 1)
        self.assertEqual(self.gh.writes, [])
        self.assertIn("a canary ran code", self.summary.read_text())

    def test_not_deployable_exits_1(self):
        self.assertEqual(self.run_report({"a": deck()}, deploy_ok=False), 1)
        self.assertIn("Not deployed", self.summary.read_text())

    def test_missing_or_unreadable_outcome(self):
        self.assertEqual(self.run_report(outcome=False), 1)
        self.assertEqual(self.run_report(outcome="{nope"), 1)
        self.assertIn("No readable `outcome.json`", self.summary.read_text())

    def test_invalid_repo(self):
        self.assertEqual(self.run_report({}, repo="nope"), 2)

    def test_api_failure_exits_1(self):
        self.gh.fail_write = True
        self.assertEqual(self.run_report({"s": deck(mismatch=True)}), 1)
        self.assertIn("**error:**", self.summary.read_text())

    def test_dry_run(self):
        self.gh.add("slug", "gone")
        self.assertEqual(self.run_report({"s": deck(mismatch=True)}, dry_run=True), 0)
        self.assertEqual(self.gh.writes, [])
        text = self.summary.read_text()
        self.assertIn("dry run", text)
        self.assertIn("would open issue", text)
        self.assertIn("would close #1", text)

    def test_dry_run_survives_unreadable_issues(self):
        self.gh.fail_list = True
        self.assertEqual(self.run_report({"s": deck(mismatch=True)}, dry_run=True), 0)
        self.assertIn("couldn't be read", self.summary.read_text())

    def test_summary(self):
        self.run_report({
            "a": deck(size=20 * MB, fallbacks=["title", "date"]),
            "p": deck(form="published", fallback="invalid manifest: schema 2"),
            "u": deck(form="placeholder", served=None, bundle=False,
                      unservable={"reason": "gone", "served_from": "placeholder"}),
            "h": deck(listed=False, declared=None),
            "s": deck(mismatch=True, declared="y")})
        text = self.summary.read_text()
        for needle in ("Quarto 1.10.18", "Total size: **", "| a | rendered | 0000000 |",
                       "| u | placeholder | – |", "### Served as published",
                       "invalid manifest: schema 2", "### Unservable", "- u: gone; served placeholder",
                       "### Slug mismatches", "- s: declares `y`", "### Listing fallbacks in use",
                       "- a: title, date", "### Not listed\n\n- h", "### No declared slug\n\n- h",
                       "### Largest decks", "- a: 20.0 MB", "### Issues"):
            self.assertIn(needle, text)

    def test_hub_warnings(self):
        """A skipped redirect is a warning in the summary, not a failure."""
        self.assertEqual(self.run_report({"a": deck()}), 0)
        self.assertNotIn("Hub warnings", self.summary.read_text())
        self.summary.write_text("")
        o = {"toolchain": {"quarto": "1.10.18"}, "fatal": None, "deploy_ok": True,
             "unfetchable": 0, "size": MB, "decks": {"a": deck()},
             "warnings": ["invalid redirect, skipped: old: gone isn't a current deck",
                          "invalid redirects: can't read _quarto.yml (line 1\n  col 2)"]}
        self.assertEqual(self.run_report(outcome=o), 0)
        text = self.summary.read_text()
        self.assertIn("### Hub warnings\n\n- invalid redirect, skipped: old: gone isn't a "
                      "current deck\n- invalid redirects: can't read _quarto.yml (line 1 col 2)\n",
                      text)
        self.assertEqual(self.gh.writes, [])

    def test_summary_to_stdout(self):
        os.environ.pop("GITHUB_STEP_SUMMARY")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            report.write_summary("hello")
        self.assertEqual(out.getvalue(), "hello\n")


class GhTest(unittest.TestCase):
    def test_gh_raises_on_failure(self):
        with mock.patch.object(report.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=1, stdout="", stderr="HTTP 404 Not Found")
            with self.assertRaises(report.GhError) as cm:
                report.gh(["api", "x"])
            self.assertTrue(cm.exception.not_found)


if __name__ == "__main__":
    unittest.main()
