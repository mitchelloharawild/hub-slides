"""Tests for scripts/sync.py. No network: GitHub is a fake behind sync.gh."""

import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import sync  # noqa: E402

# Mirrors sync.RESERVED (contracts.md, "Slugs").
RESERVED = {"index", "about", "404", "search", "listings", "sitemap", "robots",
            "site_libs", "shared", "cname", "feed", "scripts", "tests", "requirements",
            "readme", "styles", "license", "theme"}


def sha(n) -> str:
    return f"{n:040x}"


GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test", "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "Test", "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
}


def run(*args, cwd=None):
    p = subprocess.run(args, cwd=cwd, capture_output=True, text=True)
    if p.returncode:
        raise AssertionError(f"{args} failed: {p.stderr}")
    return p.stdout


class FakeGitHub:
    """Answers the GraphQL queries and compare calls sync.py makes."""

    def __init__(self):
        self.repos = {}       # "o/n" -> {"default", "head", "branches", "files", "manifest"}
        self.compare = {}     # (repo, base, head) -> status
        self.calls = []
        self.queries = []
        self.fail_query = None

    def repo(self, repo, branches=None, files=None, default="main", manifest=None):
        self.repos[repo] = {"default": default, "head": sha(0xdef),
                            "branches": branches or {}, "files": files or {},
                            "manifest": manifest or {}}

    def _node(self, repo, body):
        r = self.repos.get(repo)
        if r is None:
            return None
        node = {"defaultBranchRef": {"name": r["default"], "target": {"oid": r["head"]}}}
        m = re.search(r'ref\(qualifiedName: ("[^"]*")\)', body)
        if m:
            branch = json.loads(m.group(1)).removeprefix("refs/heads/")
            b = r["branches"].get(branch)
            node["ref"] = None if b is None else {
                "target": {"oid": b[0], "committedDate": b[1]}}
        for alias, expr in re.findall(r'(\w+): object\(expression: ("[^"]*")\)', body):
            ref, _, path = json.loads(expr).partition(":")
            if alias == "manifest":
                text = r["manifest"].get(ref.removeprefix("refs/heads/"))
                node[alias] = None if text is None else {"text": text}
            elif path in r["files"]:
                node[alias] = {"__typename": "Blob", "text": r["files"][path]}
            else:
                node[alias] = None
        return node

    def __call__(self, args, input=None):
        self.calls.append(args)
        assert args[0] == "api", args
        if args[1] == "graphql":
            query = args[3].removeprefix("query=")
            self.queries.append(query)
            if self.fail_query:
                raise sync.GhError("gh api: HTTP 502", json.dumps(
                    {"errors": [{"message": self.fail_query}]}))
            data, errors = {}, []
            starts = [(m.start(), m.group(1), json.loads(m.group(2)) + "/" + json.loads(m.group(3)))
                      for m in re.finditer(r'(d\d+): repository\(owner: ("[^"]*"), '
                                           r'name: ("[^"]*")\)', query)]
            for i, (pos, alias, repo) in enumerate(starts):
                end = starts[i + 1][0] if i + 1 < len(starts) else len(query)
                data[alias] = self._node(repo, query[pos:end])
                if data[alias] is None:
                    errors.append({"type": "NOT_FOUND", "path": [alias],
                                   "message": f"Could not resolve to a Repository {repo}"})
            out = json.dumps({"data": data, **({"errors": errors} if errors else {})})
            if errors:
                raise sync.GhError("gh api graphql: errors", out)
            return out
        m = re.match(r"repos/([^/]+/[^/]+)/compare/([0-9a-f]+)\.\.\.([0-9a-f]+)$", args[1])
        if m:
            status = self.compare.get(m.groups())
            if status is None:
                raise sync.GhNotFound("gh api: Not Found (HTTP 404)")
            return json.dumps({"status": status})
        raise AssertionError(f"unexpected gh call {args}")


class HubRepo(unittest.TestCase):
    """A temporary hub repository as cwd, with a fake GitHub."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name) / "hub"
        self.root.mkdir()
        env = mock.patch.dict(os.environ, GIT_ENV)
        env.start()
        self.addCleanup(env.stop)
        for k in ("GITHUB_OUTPUT", "GITHUB_ACTIONS", "GITHUB_REPOSITORY"):
            os.environ.pop(k, None)
        run("git", "init", "-q", "-b", "main", cwd=self.root)
        old = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, old)
        self.gh = FakeGitHub()
        p = mock.patch.object(sync, "gh", self.gh)
        p.start()
        self.addCleanup(p.stop)
        (self.root / "README.md").write_text("hub\n")
        (self.root / "_quarto.yml").write_text(
            "project:\n  type: website\n\n# Written by sync.py rename\nhub:\n"
            "  redirects: {}\n")

    # -- helpers

    def section(self, slug, repo=None, branch="gh-pages", source=None, url=None):
        url = url or f"https://github.com/{repo or 'owner/talk-' + slug}.git"
        cfg = [("path", f"_src/{slug}"), ("url", url), ("branch", branch)]
        if source:
            cfg.append(("source", source))
        cfg.append(("shallow", "true"))
        for k, v in cfg:
            run("git", "config", "-f", ".gitmodules", f"submodule.{slug}.{k}", v)

    def link(self, path, commit):
        # an empty folder, as an uninitialised submodule: `git add -A` keeps it
        (self.root / path).mkdir(parents=True, exist_ok=True)
        run("git", "update-index", "--add", "--cacheinfo", f"160000,{commit},{path}")

    def deck(self, slug, commit=None, **kw):
        self.section(slug, **kw)
        if commit:
            self.link(f"_src/{slug}", commit)

    def commit(self, msg="state"):
        run("git", "add", "-A")
        run("git", "commit", "-q", "--allow-empty", "-m", msg)
        return run("git", "rev-parse", "HEAD").strip()

    def main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = sync.main(list(args))
        self.out, self.err = out.getvalue(), err.getvalue()
        return code

    def gitmodules(self):
        return sync.read_gitmodules()


class TestRules(HubRepo):
    def test_reserved_mirrored(self):
        self.assertEqual(sync.RESERVED, RESERVED)

    def test_valid(self):
        self.deck("user2026", sha(1))
        self.deck("UoA2026", source="talk/index.Rmd")  # capitals; no pin yet
        self.commit()
        decks = sync.load_decks()
        self.assertEqual(decks["user2026"], {
            "repo": "owner/talk-user2026", "url": "https://github.com/owner/talk-user2026.git",
            "path": "_src/user2026", "branch": "gh-pages", "source": None, "current": sha(1)})
        self.assertIsNone(decks["UoA2026"]["current"])
        self.assertEqual(decks["UoA2026"]["source"], "talk/index.Rmd")

    def check_invalid(self, reason):
        with self.assertRaises(sync.HubError) as cm:
            sync.load_decks()
        self.assertIn("invalid .gitmodules", str(cm.exception))
        self.assertIn(reason, str(cm.exception))

    def test_name_path_mismatch(self):
        run("git", "config", "-f", ".gitmodules", "submodule.talk-x.path", "_src/x")
        run("git", "config", "-f", ".gitmodules", "submodule.talk-x.url",
            "https://github.com/o/x.git")
        run("git", "config", "-f", ".gitmodules", "submodule.talk-x.branch", "gh-pages")
        self.check_invalid("path _src/x isn't _src/talk-x")

    def test_no_path(self):
        run("git", "config", "-f", ".gitmodules", "submodule.x.branch", "gh-pages")
        self.check_invalid("section x has no path")

    def test_bad_url(self):
        self.deck("x", url="git@github.com:o/x.git")
        self.check_invalid("url 'git@github.com:o/x.git'")

    def test_file_url_allowed(self):
        self.deck("x", url="file:///tmp/repos/o/x.git")
        with mock.patch.dict(os.environ, {"HUB_REPO_URL_BASE": "file:///tmp/repos"}):
            self.assertEqual(sync.load_decks()["x"]["repo"], "o/x")
        with mock.patch.dict(os.environ):
            os.environ.pop("HUB_REPO_URL_BASE", None)
            self.check_invalid("file:// URLs need HUB_REPO_URL_BASE set")

    def test_no_branch(self):
        run("git", "config", "-f", ".gitmodules", "submodule.x.path", "_src/x")
        run("git", "config", "-f", ".gitmodules", "submodule.x.url", "https://github.com/o/x.git")
        self.check_invalid("section x has no branch")

    def test_unsafe_source(self):
        self.deck("x", source="../x.Rmd")
        self.check_invalid("source '../x.Rmd'")

    def test_bad_and_reserved_slugs(self):
        self.deck("about")
        self.check_invalid("about is reserved")
        Path(".gitmodules").unlink()
        self.deck("README")  # README.md is tracked at the root: reserved twice over
        self.commit()
        self.check_invalid("reserved")
        Path(".gitmodules").unlink()
        (self.root / "notes.txt").write_text("x")
        self.commit()
        self.deck("notes")
        self.check_invalid("notes is reserved (a name at the hub's root)")

    def test_case_duplicates(self):
        self.deck("Deck")
        self.deck("deck", repo="o/other")
        self.check_invalid("differ only in case")

    def test_gitlink_without_section(self):
        self.link("_src/orphan", sha(1))
        self.check_invalid("gitlink _src/orphan has no section")

    def test_redirect_rules(self):
        self.deck("melburn2017")
        Path("_quarto.yml").write_text("hub:\n  redirects:\n    MelbURN17: melburn2017\n")
        self.assertEqual(self.load_decks_warnings(), "")
        # a bad redirect is a warning, never a reason to stop syncing the decks
        for text, why in (
                ("hub:\n  redirects:\n    MELBURN2017: melburn2017\n",
                 "invalid redirect, the build skips it: MELBURN2017 is a current deck's slug"),
                ("hub:\n  redirects:\n    old: nowhere\n",
                 "invalid redirect, the build skips it: old: nowhere isn't a current deck"),
                ("hub:\n  redirects:\n    bad_old: melburn2017\n", "doesn't match"),
                ("hub:\n  redirects: [a, b]\n",
                 "`hub: redirects:` must be a map; the build ignores the redirects"),
                ("hub: [\n", "can't read _quarto.yml")):
            Path("_quarto.yml").write_text(text)
            self.assertIn(why, self.load_decks_warnings(), text)

    def load_decks_warnings(self):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(set(sync.load_decks()), {"melburn2017"})
        return err.getvalue()

    def test_resolve_with_a_stale_redirect(self):
        self.deck("a", sha(1))
        self.gh.repo("owner/talk-a", branches={"gh-pages": (sha(2), "x")})
        Path("_quarto.yml").write_text("hub:\n  redirects:\n    old: gone\n")
        self.assertEqual(self.main("resolve", "--out", "pins.json"), 0, self.err)
        self.assertIn("old: gone isn't a current deck", self.err)
        self.assertEqual(json.loads(Path("pins.json").read_text())["decks"]["a"]["target"],
                         sha(2))

    def test_cli_exit_code(self):
        run("git", "config", "-f", ".gitmodules", "submodule.x.branch", "gh-pages")
        self.assertEqual(self.main("resolve", "--out", "pins.json"), 1)
        self.assertIn("invalid .gitmodules", self.err)


FM_QMD = ("---\nformat: letterbox-revealjs\npagetitle: Vectors\nhub:\n  slug: user2026\n"
          "---\n\n## Hi\n")


class TestResolve(HubRepo):
    def setUp(self):
        super().setUp()
        self.gh.repo("owner/talk-user2026", branches={"gh-pages": (sha(2), "2026-07-09T07:12:44Z")},
                     files={"index.qmd": FM_QMD, "_quarto.yml": "project:\n  type: default\n"})
        self.gh.repo("owner/talk-fable", branches={"user2019": (sha(3), "2019-07-10T00:00:00Z")},
                     files={"user2019/index.Rmd": "---\ntitle: fable\n---\nx\n",
                            "index.Rmd": "---\ntitle: wrong\n---\n"})
        self.gh.repo("owner/talk-old", branches={"gh-pages": (sha(4), "2018-01-01T00:00:00Z")},
                     files={"index.Rmd": "---\ntitle: old\noutput: xaringan\n---\n"})

    def test_resolve(self):
        self.deck("user2026", sha(1))
        self.deck("user2019", sha(3), repo="owner/talk-fable", branch="user2019",
                  source="user2019/index.Rmd")
        self.deck("old", sha(4))
        self.commit()
        gh_out = Path(self.tmp.name) / "out"
        os.environ["GITHUB_OUTPUT"] = str(gh_out)
        self.assertEqual(self.main("resolve", "--out", "pins.json"), 0, self.err)
        pins = json.loads(Path("pins.json").read_text())
        self.assertEqual(pins["base"], run("git", "rev-parse", "HEAD").strip())
        self.assertTrue(pins["changed"])
        self.assertEqual(gh_out.read_text(), "changed=true\n")
        u = pins["decks"]["user2026"]
        self.assertEqual(u, {
            "repo": "owner/talk-user2026", "url": "https://github.com/owner/talk-user2026.git",
            "path": "_src/user2026", "branch": "gh-pages", "source": None,
            "current": sha(1), "target": sha(2), "target_error": None,
            "target_committed": "2026-07-09T07:12:44Z",
            "frontmatter": {"ref": sha(0xdef), "default_branch": "main", "source": "index.qmd",
                            "document": FM_QMD.split("---\n")[1].rstrip("\n"),
                            "project": "project:\n  type: default\n"}})
        f = pins["decks"]["user2019"]
        self.assertEqual((f["target"], f["frontmatter"]["source"], f["frontmatter"]["document"]),
                         (sha(3), "user2019/index.Rmd", "title: fable"))
        o = pins["decks"]["old"]["frontmatter"]
        self.assertEqual((o["source"], o["document"], o["project"]),
                         ("index.Rmd", "title: old\noutput: xaringan", None))
        self.assertEqual(len(self.gh.queries), 1)
        self.assertIn('object(expression: "HEAD:index.qmd")', self.gh.queries[0])
        self.assertIn('ref(qualifiedName: "refs/heads/user2019")', self.gh.queries[0])

    def test_unchanged(self):
        self.deck("user2026", sha(2))
        self.commit()
        self.assertEqual(self.main("resolve", "--out", "pins.json"), 0)
        self.assertFalse(json.loads(Path("pins.json").read_text())["changed"])

    def test_no_pin_yet_is_changed(self):
        self.deck("user2026")
        self.commit()
        self.main("resolve", "--out", "pins.json")
        pins = json.loads(Path("pins.json").read_text())
        self.assertTrue(pins["changed"])
        self.assertIsNone(pins["decks"]["user2026"]["current"])

    def test_missing_repo_and_branch(self):
        self.deck("gone", sha(5), repo="owner/talk-gone")
        self.deck("nobranch", sha(4), repo="owner/talk-old", branch="main")
        self.commit()
        self.assertEqual(self.main("resolve", "--out", "pins.json"), 0, self.err)
        d = json.loads(Path("pins.json").read_text())["decks"]
        self.assertEqual((d["gone"]["target"], d["gone"]["target_error"], d["gone"]["frontmatter"]),
                         (None, "repository owner/talk-gone not found", None))
        self.assertEqual((d["nobranch"]["target"], d["nobranch"]["target_error"]),
                         (None, "branch main not found in owner/talk-old"))
        self.assertIsNotNone(d["nobranch"]["frontmatter"])

    def test_blob_too_large(self):
        self.gh.repo("owner/talk-big", branches={"gh-pages": (sha(6), "2026-01-01T00:00:00Z")},
                     files={"index.qmd": None})
        self.deck("big", sha(6), repo="owner/talk-big")
        self.commit()
        self.main("resolve", "--out", "pins.json")
        fm = json.loads(Path("pins.json").read_text())["decks"]["big"]["frontmatter"]
        self.assertEqual((fm["source"], fm["document"]), ("index.qmd", None))
        self.assertIn("too large", self.err)

    def test_whole_query_error_fails(self):
        self.deck("user2026", sha(1))
        self.commit()
        self.gh.fail_query = "Something went wrong"
        self.assertEqual(self.main("resolve", "--out", "pins.json"), 1)
        self.assertIn("GraphQL query failed: Something went wrong", self.err)
        self.assertFalse(Path("pins.json").exists())

    def test_batches_of_25(self):
        for i in range(30):
            self.gh.repo(f"owner/t{i}", branches={"gh-pages": (sha(100 + i), "2026-01-01T00:00:00Z")})
            self.deck(f"deck{i}", repo=f"owner/t{i}")
        self.commit()
        self.assertEqual(self.main("resolve", "--out", "pins.json"), 0, self.err)
        self.assertEqual(len(self.gh.queries), 2)
        self.assertEqual(self.gh.queries[1].count(": repository("), 5)
        d = json.loads(Path("pins.json").read_text())["decks"]
        self.assertEqual(d["deck29"]["target"], sha(129))
        self.assertEqual(d["deck0"]["target"], sha(100))


class TestPinsFromTree(HubRepo):
    def test_offline(self):
        self.deck("user2026", sha(1))
        self.deck("new")
        self.commit()
        self.assertEqual(self.main("pins-from-tree", "--offline", "--out", "p.json"), 0)
        d = json.loads(Path("p.json").read_text())["decks"]
        self.assertEqual((d["user2026"]["current"], d["user2026"]["target"],
                          d["user2026"]["frontmatter"], d["user2026"]["target_committed"]),
                         (sha(1), sha(1), None, None))
        self.assertEqual((d["new"]["target"], d["new"]["target_error"]), (None, "no pin yet"))
        self.assertEqual(self.gh.calls, [])

    def test_online_fetches_front_matter(self):
        self.gh.repo("owner/talk-user2026", files={"index.qmd": FM_QMD})
        self.deck("user2026", sha(1))
        self.commit()
        self.main("pins-from-tree", "--out", "p.json")
        d = json.loads(Path("p.json").read_text())["decks"]["user2026"]
        self.assertEqual(d["target"], sha(1))
        self.assertIn("slug: user2026", d["frontmatter"]["document"])
        self.assertNotIn("ref(", self.gh.queries[0])


class TestApply(HubRepo):
    REPO = "owner/talk-user2026"

    def setUp(self):
        super().setUp()
        self.deck("user2026", sha(1))
        self.deck("held", sha(10), repo="owner/held")
        self.deck("new", repo="owner/new")
        self.base = self.commit()

    def pins(self, **targets):
        decks = {}
        for slug, d in sync.load_decks().items():
            decks[slug] = {"repo": d["repo"], "url": d["url"], "path": d["path"],
                           "branch": d["branch"], "source": None, "current": d["current"],
                           "target": targets.get(slug, d["current"]), "target_error": None,
                           "target_committed": None, "frontmatter": None}
            # the live branch head apply asks for: the target, unless a test
            # changes it with live()
            self.live(slug, decks[slug]["target"])
        Path("pins.json").write_text(json.dumps({"base": self.base, "changed": True,
                                                 "decks": decks}))
        return decks

    def live(self, slug, head):
        d = sync.load_decks()[slug]
        self.gh.repo(d["repo"], branches={d["branch"]: (head, "2026-12-01T00:00:00Z")}
                     if head else {})

    def outcome(self, decks, fatal=None, deploy_ok=True, **served):
        out = {"fatal": fatal, "deploy_ok": deploy_ok, "decks": {}}
        for slug, d in decks.items():
            s = served.get(slug, d["target"])
            out["decks"][slug] = {"form": "rendered", "served": s, "current": d["current"],
                                  "target": d["target"]}
        Path("outcome.json").write_text(json.dumps(out))

    def apply(self):
        gh_out = Path(self.tmp.name) / "gh_out"
        gh_out.unlink(missing_ok=True)
        os.environ["GITHUB_OUTPUT"] = str(gh_out)
        code = self.main("apply", "--pins", "pins.json", "--outcome", "outcome.json",
                         "--no-push")
        return code, dict(line.split("=", 1) for line in gh_out.read_text().splitlines())

    def links(self):
        return sync.read_gitlinks()

    def test_moves_when_served_is_target_head(self):
        decks = self.pins(user2026=sha(2), new=sha(20))
        # held: its target can't be served, the previous pin is
        decks["held"]["target"] = sha(11)
        Path("pins.json").write_text(json.dumps({"base": self.base, "changed": True,
                                                 "decks": decks}))
        self.outcome(decks, held=sha(10))
        code, out = self.apply()
        self.assertEqual(code, 0, self.err)
        self.assertEqual(out["committed"], "true")
        self.assertEqual(out["superseded"], "false")
        self.assertEqual(self.links(), {"_src/user2026": sha(2), "_src/held": sha(10),
                                        "_src/new": sha(20)})
        msg = run("git", "log", "-1", "--format=%B")
        self.assertEqual(msg.strip(), f"Sync decks\n\nuser2026: {sha(1)[:7]} -> {sha(2)[:7]}\n"
                                      f"new: (none) -> {sha(20)[:7]}")
        self.assertEqual(out["head"], run("git", "rev-parse", "HEAD").strip())

    def test_one_deck_subject(self):
        decks = self.pins(user2026=sha(2))
        self.outcome(decks)
        self.apply()
        self.assertEqual(run("git", "log", "-1", "--format=%s").strip(), "Update user2026")

    def test_ancestor_of_head_moves(self):
        decks = self.pins(user2026=sha(3))
        out = {"fatal": None, "deploy_ok": True, "decks": {
            "user2026": {"served": sha(2), "target": sha(2)}}}
        Path("outcome.json").write_text(json.dumps(out))
        self.gh.compare[(self.REPO, sha(2), sha(3))] = "ahead"
        code, o = self.apply()
        self.assertEqual(self.links()["_src/user2026"], sha(2))
        self.gh.compare[(self.REPO, sha(2), sha(3))] = "identical"
        self.assertEqual(sync.new_pin("user2026", sync.load_decks()["user2026"] | {"current": sha(1)},
                                      decks["user2026"], {"served": sha(2), "target": sha(2)},
                                      sha(3)),
                         sha(2))

    def test_live_head_not_pins_target_decides(self):
        # pins.json claims sha(2) is the head; GitHub says sha(5)
        decks = self.pins(user2026=sha(2))
        self.outcome(decks)
        self.live("user2026", sha(5))
        code, out = self.apply()
        self.assertEqual((code, out["committed"]), (0, "false"))
        self.assertIn("isn't on", self.err)
        self.assertEqual(self.links()["_src/user2026"], sha(1))
        self.assertTrue(any("refs/heads/gh-pages" in q for q in self.gh.queries))
        # ... and sha(2) is behind it: still kept
        self.gh.compare[(self.REPO, sha(2), sha(5))] = "behind"
        code, out = self.apply()
        self.assertEqual(out["committed"], "false")
        # an ancestor of the live head moves
        self.gh.compare[(self.REPO, sha(2), sha(5))] = "ahead"
        code, out = self.apply()
        self.assertEqual(out["committed"], "true", self.err)
        self.assertEqual(self.links()["_src/user2026"], sha(2))

    def test_branch_gone_stays(self):
        decks = self.pins(user2026=sha(2))
        self.outcome(decks)
        self.live("user2026", None)
        code, out = self.apply()
        self.assertEqual(out["committed"], "false")
        self.assertIn("can't read the head", self.err)

    def test_no_query_without_candidates(self):
        decks = self.pins()
        self.outcome(decks)
        code, out = self.apply()
        self.assertEqual(out["committed"], "false")
        self.assertEqual(self.gh.queries, [])

    def test_not_an_ancestor_stays(self):
        decks = self.pins(user2026=sha(3))
        Path("outcome.json").write_text(json.dumps({"fatal": None, "decks": {
            "user2026": {"served": sha(2), "target": sha(2)}}}))
        for status in ("behind", "diverged", None):
            if status:
                self.gh.compare[(self.REPO, sha(2), sha(3))] = status
            else:
                self.gh.compare.clear()
            code, out = self.apply()
            self.assertEqual(code, 0)
            self.assertEqual(out["committed"], "false")
            self.assertEqual(self.links()["_src/user2026"], sha(1))

    def test_served_not_target_stays(self):
        decks = self.pins(user2026=sha(2))
        self.outcome(decks, user2026=sha(1))  # previous served
        code, out = self.apply()
        self.assertEqual(out["committed"], "false")
        decks = self.pins(user2026=sha(2))
        self.outcome(decks, user2026=None)  # placeholder
        code, out = self.apply()
        self.assertEqual(out["committed"], "false")
        self.assertEqual(self.links()["_src/user2026"], sha(1))

    def test_fatal_undeployable_or_missing_outcome_stays(self):
        decks = self.pins(user2026=sha(2))
        for kw in ({"fatal": "canary ran"}, {"deploy_ok": False}):
            self.outcome(decks, **kw)
            code, out = self.apply()
            self.assertEqual((code, out["committed"]), (0, "false"))
        Path("outcome.json").unlink()
        code, out = self.apply()
        self.assertEqual((code, out["committed"]), (0, "false"))
        self.assertEqual(self.links()["_src/user2026"], sha(1))

    def test_forged_url_rejected(self):
        decks = self.pins(user2026=sha(2))
        decks["user2026"]["url"] = "https://github.com/evil/x.git"
        Path("pins.json").write_text(json.dumps({"base": self.base, "decks": decks}))
        self.outcome(decks)
        code, out = self.apply()
        self.assertEqual(out["committed"], "false")

    def test_bad_sha_rejected(self):
        decks = self.pins(user2026="HEAD")
        self.outcome(decks)
        code, out = self.apply()
        self.assertEqual(out["committed"], "false")

    def test_superseded(self):
        decks = self.pins(user2026=sha(2))
        self.outcome(decks)
        self.commit("another commit on main")
        code, out = self.apply()
        self.assertEqual(code, 0)
        self.assertEqual(out["superseded"], "true")
        self.assertEqual(self.links()["_src/user2026"], sha(1))

    def test_push_and_rejected_push(self):
        origin = Path(self.tmp.name) / "origin.git"
        run("git", "init", "-q", "--bare", str(origin))
        run("git", "remote", "add", "origin", str(origin))
        run("git", "push", "-q", "origin", "main")
        decks = self.pins(user2026=sha(2))
        self.outcome(decks)
        gh_out = Path(self.tmp.name) / "gh_out"
        os.environ["GITHUB_OUTPUT"] = str(gh_out)
        self.assertEqual(self.main("apply", "--pins", "pins.json", "--outcome", "outcome.json"), 0,
                         self.err)
        self.assertEqual(run("git", "rev-parse", "main", cwd=origin).strip(),
                         run("git", "rev-parse", "HEAD").strip())
        # someone else pushed meanwhile: superseded, not an error
        run("git", "reset", "-q", "--hard", self.base)
        other = Path(self.tmp.name) / "other"
        run("git", "clone", "-q", "-b", "main", str(origin), str(other))
        run("git", "commit", "-q", "--allow-empty", "-m", "other", cwd=other)
        run("git", "push", "-q", "origin", "main", cwd=other)
        gh_out.unlink()
        self.assertEqual(self.main("apply", "--pins", "pins.json", "--outcome", "outcome.json"), 0,
                         self.err)
        out = dict(line.split("=", 1) for line in gh_out.read_text().splitlines())
        self.assertEqual((out["superseded"], out["committed"]), ("true", "false"))


class TestAdd(HubRepo):
    def test_add_from_manifest(self):
        manifest = json.dumps({"schema": 1, "metadata": {"hub": {"slug": "user2027"}}})
        self.gh.repo("me/talk-2027", branches={"gh-pages": (sha(1), "x")},
                     manifest={"gh-pages": manifest})
        self.assertEqual(self.main("add", "me/talk-2027"), 0, self.err)
        self.assertEqual(self.gitmodules()["user2027"], {
            "path": "_src/user2027", "url": "https://github.com/me/talk-2027.git",
            "branch": "gh-pages", "shallow": "true"})
        self.assertEqual(sync.read_gitlinks(), {})
        self.assertIn(".gitmodules", sync.staged_paths())
        self.assertIn('git commit -m "Add user2027"', self.out)

    def test_add_from_front_matter(self):
        self.gh.repo("me/talk-fable", branches={"user2019": (sha(1), "x")},
                     files={"user2019/index.Rmd": "---\ntitle: x\nhub:\n  slug: user2019\n---\n"})
        self.assertEqual(self.main("add", "me/talk-fable", "--branch", "user2019", "--source",
                                   "user2019/index.Rmd"), 0, self.err)
        self.assertEqual(self.gitmodules()["user2019"]["source"], "user2019/index.Rmd")
        self.assertEqual(self.gitmodules()["user2019"]["branch"], "user2019")

    def test_add_legacy_slides_hub_key(self):
        """The earlier `slides-hub` key still declares the slug, as in stage.py."""
        manifest = json.dumps({"schema": 1, "metadata": {"slides-hub": {"slug": "old2025"}}})
        self.gh.repo("me/talk-old", branches={"gh-pages": (sha(1), "x")},
                     manifest={"gh-pages": manifest})
        self.assertEqual(self.main("add", "me/talk-old"), 0, self.err)
        self.assertIn("old2025", self.gitmodules())
        self.gh.repo("me/talk-old-fm", branches={"gh-pages": (sha(2), "x")},
                     files={"index.qmd": "---\nslides-hub:\n  slug: oldfm\n---\n"})
        self.assertEqual(self.main("add", "me/talk-old-fm"), 0, self.err)
        self.assertIn("oldfm", self.gitmodules())

    def test_add_slug_from_project_metadata(self):
        self.gh.repo("me/t", branches={"gh-pages": (sha(1), "x")},
                     files={"index.qmd": "---\nformat: revealjs\n---\n",
                            "_quarto.yml": "metadata:\n  hub:\n    slug: proj\n"})
        self.assertEqual(self.main("add", "me/t"), 0, self.err)
        self.assertIn("proj", self.gitmodules())

    def test_refusals(self):
        self.gh.repo("me/noslug", branches={"gh-pages": (sha(1), "x")},
                     files={"index.qmd": "---\nformat: revealjs\n---\n"})
        self.assertEqual(self.main("add", "me/noslug"), 1)
        self.assertIn("declares no `hub: slug`", self.err)
        self.assertEqual(self.main("add", "me/missing"), 1)
        self.assertIn("repository me/missing not found", self.err)
        self.assertEqual(self.main("add", "me/noslug", "--branch", "nope"), 1)
        self.assertIn("branch nope not found", self.err)
        self.assertEqual(self.main("add", "not-a-repo"), 1)
        for slug, why in (("about", "reserved"), ("Taken", "already a deck"),
                          ("bad_slug", "doesn't match"), ("OldName", "redirect's old slug")):
            self.gh.repo("me/x", branches={"gh-pages": (sha(1), "x")},
                         files={"index.qmd": f"---\nhub:\n  slug: {slug}\n---\n"})
            self.deck("taken", repo="me/other")
            Path("_quarto.yml").write_text("hub:\n  redirects:\n    oldname: taken\n")
            self.assertEqual(self.main("add", "me/x"), 1, slug)
            self.assertIn(why, self.err, slug)
        self.assertEqual(set(self.gitmodules()), {"taken"})


class TestHandEdits(HubRepo):
    def setUp(self):
        super().setUp()
        self.deck("a", sha(1))
        self.deck("b", sha(2), repo="owner/b")
        self.commit()

    def test_remove(self):
        self.assertEqual(self.main("remove", "a"), 0, self.err)
        self.assertEqual(set(self.gitmodules()), {"b"})
        self.assertEqual(sync.read_gitlinks(), {"_src/b": sha(2)})
        self.assertEqual(self.main("remove", "zzz"), 1)

    def test_remove_drops_its_redirects(self):
        Path("_quarto.yml").write_text(
            "project:\n  type: website\n\nhub:\n  redirects:\n"
            "    # old names\n    x: a   # renamed\n    y: b\n    z: a\nnext: 1\n")
        self.assertEqual(self.main("remove", "a"), 0, self.err)
        self.assertEqual(Path("_quarto.yml").read_text(),
                         "project:\n  type: website\n\nhub:\n  redirects:\n"
                         "    # old names\n    y: b\nnext: 1\n")
        self.assertIn("dropped the redirect(s) to a: x, z", self.err)
        self.assertIn("_quarto.yml", sync.staged_paths())
        sync.load_decks()
        # the last one leaves an empty map
        self.assertEqual(self.main("remove", "b"), 0, self.err)
        self.assertEqual(sync.load_redirects(), {})
        self.assertEqual(sync.load_decks(), {})

    def test_remove_without_redirects_leaves_quarto_yml(self):
        before = Path("_quarto.yml").read_text()
        self.assertEqual(self.main("remove", "a"), 0, self.err)
        self.assertEqual(Path("_quarto.yml").read_text(), before)
        self.assertNotIn("_quarto.yml", sync.staged_paths())

    def test_remove_refused_when_redirects_cant_be_edited(self):
        Path("_quarto.yml").write_text("hub:\n  redirects: {x: a}\n")
        before = Path(".gitmodules").read_text()
        self.assertEqual(self.main("remove", "a"), 1)
        self.assertIn("block map", self.err)
        self.assertEqual(Path(".gitmodules").read_text(), before)
        self.assertEqual(sync.staged_paths(), [])

    def test_branch(self):
        self.gh.repo("owner/talk-a", branches={"main": (sha(3), "x")})
        self.assertEqual(self.main("branch", "a", "main"), 0, self.err)
        self.assertEqual(self.gitmodules()["a"]["branch"], "main")
        self.assertEqual(self.main("branch", "a", "nope"), 1)
        self.assertIn("branch nope not found", self.err)

    def test_source(self):
        self.assertEqual(self.main("source", "a", "talk/index.Rmd"), 0, self.err)
        self.assertEqual(self.gitmodules()["a"]["source"], "talk/index.Rmd")
        self.assertEqual(self.main("source", "a", "-"), 0, self.err)
        self.assertNotIn("source", self.gitmodules()["a"])
        self.assertEqual(self.main("source", "a", "/etc/x"), 1)

    def test_rename_and_back(self):
        self.assertEqual(self.main("rename", "a", "alpha"), 0, self.err)
        g = self.gitmodules()
        self.assertEqual(set(g), {"alpha", "b"})
        self.assertEqual(g["alpha"]["path"], "_src/alpha")
        self.assertEqual(sync.read_gitlinks(), {"_src/alpha": sha(1), "_src/b": sha(2)})
        text = Path("_quarto.yml").read_text()
        self.assertIn("# Written by sync.py rename", text)
        self.assertEqual(sync.load_redirects(), {"a": "alpha"})
        sync.load_decks()
        # no chains
        self.assertEqual(self.main("rename", "alpha", "alpha2"), 0, self.err)
        self.assertEqual(sync.load_redirects(), {"a": "alpha2", "alpha": "alpha2"})
        # back: the entry that would point at itself goes
        self.assertEqual(self.main("rename", "alpha2", "alpha"), 0, self.err)
        self.assertEqual(sync.load_redirects(), {"a": "alpha", "alpha2": "alpha"})
        sync.load_decks()
        self.assertEqual(self.main("rename", "b", "a"), 1)  # a is a redirect's old slug
        self.assertIn("redirect's old slug", self.err)
        self.assertEqual(self.main("rename", "b", "alpha"), 1)
        self.assertIn("already a deck", self.err)

    def test_rename_case_only_refused(self):
        before = (Path(".gitmodules").read_text(), Path("_quarto.yml").read_text()
                  if Path("_quarto.yml").exists() else None)
        self.assertEqual(self.main("rename", "a", "A"), 1)
        self.assertIn("only in letter case", self.err)
        self.assertEqual(before, (Path(".gitmodules").read_text(),
                                  Path("_quarto.yml").read_text()
                                  if Path("_quarto.yml").exists() else None))
        sync.load_decks()
        self.assertEqual(self.main("rename", "a", "alpha"), 0, self.err)

    def test_edit_redirects_text(self):
        e = sync.edit_redirects
        self.assertEqual(e("", "a", "b"), "hub:\n  redirects:\n    a: b\n")
        self.assertEqual(e("x: 1\n", "a", "b"), "x: 1\n\nhub:\n  redirects:\n    a: b\n")
        self.assertEqual(e("hub:\n  other: 1\n", "a", "b"),
                         "hub:\n  redirects:\n    a: b\n  other: 1\n")
        self.assertEqual(e("hub:\n  redirects: {}  # keep\nz: 1\n", "a", "b"),
                         "hub:\n  redirects:  # keep\n    a: b\nz: 1\n")
        self.assertEqual(
            e("hub:\n  redirects:\n    x: a   # old\n    y: c\nnext: 1\n", "a", "b"),
            "hub:\n  redirects:\n    x: b  # old\n    y: c\n    a: b\nnext: 1\n")
        with self.assertRaises(sync.HubError):
            e("hub:\n  redirects: {x: y}\n", "a", "b")


class TestImport(HubRepo):
    """A tree like today's: root submodules, legacy names, git@ URLs."""

    def setUp(self):
        super().setUp()
        Path("_quarto.yml").unlink()
        gm = [("talk-melburn2017", "MelbURN17", "git@github.com:me/talk-melburn2017.git"),
              ("talk-fable-combinations", "user2019", "git@github.com:me/talk-fable-combinations"),
              ("acefa-crps", "acefa-crps", "https://github.com/me/talk-acefa-crps.git")]
        for name, path, url in gm:
            run("git", "config", "-f", ".gitmodules", f"submodule.{name}.path", path)
            run("git", "config", "-f", ".gitmodules", f"submodule.{name}.url", url)
            run("git", "config", "-f", ".gitmodules", f"submodule.{name}.branch", "gh-pages")
        run("git", "config", "-f", ".gitmodules", "submodule.stray.branch", "gh-pages")
        self.link("MelbURN17", sha(1))
        self.link("user2019", sha(2))
        self.link("acefa-crps", sha(3))
        (self.root / "prato-discussant").mkdir()
        (self.root / "prato-discussant/index.html").write_text("x")
        Path("ws.yml").write_text(
            "decks:\n  - repo: me/talk-melburn2017\n    slug: MelbURN17\n    branch: master\n"
            "  - repo: me/talk-fable-combinations\n    slug: user2019\n    branch: user2019\n"
            "    source: user2019/index.Rmd\n")
        self.commit()
        self.before = run("git", "ls-files", "-s")

    def test_dry_run(self):
        self.assertEqual(self.main("import", "--from-tree", "--dry-run", "--worksheet", "ws.yml"),
                         0, self.err)
        self.assertRegex(self.out, rf"MelbURN17 +MelbURN17 +_src/MelbURN17 +{sha(1)} +"
                                   r"https://github\.com/me/talk-melburn2017\.git +master")
        self.assertIn("user2019/index.Rmd", self.out)
        self.assertIn('dropped legacy section: [submodule "stray"]: no path', self.out)
        self.assertIn("folder committed directly, not a submodule (left as is): "
                      "prato-discussant/", self.out)
        self.assertEqual(run("git", "ls-files", "-s"), self.before)
        self.assertEqual(run("git", "status", "--porcelain"), "")

    def test_import(self):
        self.assertEqual(self.main("import", "--from-tree", "--worksheet", "ws.yml"), 0, self.err)
        self.assertEqual(sync.read_gitlinks(prefix=None), {
            "_src/MelbURN17": sha(1), "_src/user2019": sha(2), "_src/acefa-crps": sha(3)})
        g = self.gitmodules()
        self.assertEqual(list(g), ["acefa-crps", "MelbURN17", "user2019"])
        self.assertEqual(g["user2019"], {"path": "_src/user2019",
                                         "url": "https://github.com/me/talk-fable-combinations.git",
                                         "branch": "user2019", "source": "user2019/index.Rmd",
                                         "shallow": "true"})
        self.assertEqual(g["acefa-crps"]["branch"], "gh-pages")
        self.assertEqual(g["MelbURN17"]["branch"], "master")
        self.assertTrue((self.root / "prato-discussant/index.html").is_file())
        sync.load_decks()
        self.assertIn("git commit", self.out)

    def test_populated_checkout_moves(self):
        sub = Path(self.tmp.name) / "subrepo"
        sub.mkdir()
        run("git", "init", "-q", "-b", "gh-pages", cwd=sub)
        (sub / "index.html").write_text("deck")
        run("git", "add", ".", cwd=sub)
        run("git", "commit", "-q", "-m", "x", cwd=sub)
        head = run("git", "rev-parse", "HEAD", cwd=sub).strip()
        run("git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", "--name",
            "talk-new", str(sub), "newdeck")
        run("git", "config", "-f", ".gitmodules", "submodule.talk-new.url",
            "git@github.com:me/talk-new.git")
        self.commit()
        self.assertEqual(self.main("import", "--from-tree", "--worksheet", "ws.yml"), 0, self.err)
        self.assertEqual(sync.read_gitlinks()["_src/newdeck"], head)
        self.assertEqual((self.root / "_src/newdeck/index.html").read_text(), "deck")
        self.assertFalse((self.root / "newdeck").exists())

    def test_stops_without_changes(self):
        run("git", "config", "-f", ".gitmodules", "submodule.dup.path", "acefa-crps")
        self.assertEqual(self.main("import", "--from-tree", "--worksheet", "ws.yml"), 1)
        self.assertIn("gitlink acefa-crps has 2 sections", self.err)
        self.assertIn("nothing changed", self.err)
        self.assertEqual(run("git", "ls-files", "-s"), self.before)

    def test_worksheet_repo_mismatch_stops(self):
        Path("ws.yml").write_text("decks:\n  - repo: me/other\n    slug: MelbURN17\n")
        self.assertEqual(self.main("import", "--from-tree", "--worksheet", "ws.yml"), 1)
        self.assertIn("the worksheet says me/other", self.err)

    def test_orphan_gitlink_stops(self):
        self.link("orphan", sha(9))
        self.assertEqual(self.main("import", "--from-tree", "--worksheet", "ws.yml"), 1)
        self.assertIn("gitlink orphan has 0 sections", self.err)


if __name__ == "__main__":
    unittest.main()
