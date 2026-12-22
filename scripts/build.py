#!/usr/bin/env python3
"""Build the slides hub: fetch, stage and render each deck, then the hub's pages.

    scripts/build.py [--pins pins.json] [--only <slug>] [--no-remote] [--fetch-only]

1. Block the R, Python and Julia engines for every Quarto subprocess, and
   prove it with the canaries in _canary/ (each must fail to render).
2. Remove staged folders left from an earlier build (those holding
   .hub-staged), with their _freeze/<slug>/, and start with an empty _site/.
3. For each deck in pins.json: fetch its target commit (cached in
   _cache/trees/), or, if that can't be fetched or has no entry page, the
   current pin, the cached tree of the commit last served, or nothing (a
   placeholder). A commit with a bundle is staged into <slug>/.
4. Share images that appear in two or more staged decks (shared/ and
   _data/shared-media.json).
5. Render each staged deck's documents to their manifest formats
   (--use-freezer --no-clean) and check it (same files as published, links
   resolve). A deck that fails is served as published, at the same commit.
6. Write _data/talks.yml, render the hub's pages, rewrite the feed's links,
   write latest.json, copy as-published decks, write placeholders and redirect pages, add the
   analytics snippet to every served page, and write outcome.json.

See _dev/building.md and _dev/contracts.md. Run from the hub's root.
Python 3.12, standard library plus PyYAML. No GitHub API: the build job has
no token; trees are fetched with plain git.
"""

from __future__ import annotations

import argparse
import copy
import datetime as dt
import hashlib
import html
import html.parser
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stage as stagemod  # noqa: E402
import sync as syncmod  # noqa: E402

MARKER = stagemod.MARKER
ENGINE_SHIMS = ["R", "Rscript", "python", "python3", "julia"]
# Quarto's children get only these variables (contracts.md, "Amendments after
# the independent review"): never GITHUB_*, ACTIONS_*, RUNNER_*, tokens,
# BASH_ENV, NODE_OPTIONS or HUB_REPO_URL_BASE.
ENGINE_ENV_KEEP = {"PATH", "HOME", "LANG", "TZ", "TMPDIR", "TERM", "USER", "DENO_DIR", "CI"}
ENGINE_ENV_KEEP_PREFIX = ("LC_", "XDG_")
ENGINE_SIGNS = [
    "Unable to locate an installed version of R",
    "Unable to locate an installed version of Python",
    "Ensuring an updated julia server environment failed",
    "julia server",
    "No valid Julia installation",
]
ERROR_MAX = 4000
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
PROGRESS = re.compile(r"^\s*\[\s*\d+/\d+\]\s+(\S.*?)\s*$")
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".avif"}
GITHUB = "https://github.com"
RAW_GITHUB = "https://raw.githubusercontent.com"
MAX_SOURCE_IMAGE = 10 * 1024 * 1024
SITE_AUTHOR = "Mitchell O'Hara-Wild"
MAX_UNFETCHABLE = 3
MAX_BROKEN = 20
MAX_LATEST = 6
HUB_PAGES = ("index.qmd", "about.qmd", "404.qmd")
COPY_SKIP = {".nojekyll", "CNAME"}
HUB_KEYS = {"repo", "url", "slug", "listed", "entry", "exclude", "video"}


class DeckError(Exception):
    """Something wrong with one deck at one commit."""


class Fatal(Exception):
    """A hub problem: the build stops."""


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def warn(msg: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning::{msg}", file=sys.stderr, flush=True)
    else:
        print(f"warning: {msg}", file=sys.stderr, flush=True)


def now_iso() -> str:
    return dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean_text(s: str) -> str:
    return ANSI.sub("", s).replace("\r", "\n")


def truncate(msg: str, n: int = ERROR_MAX) -> str:
    msg = msg.strip()
    return msg if len(msg) <= n else msg[: n - 15].rstrip() + "\n… (truncated)"


def tail(text: str, lines: int = 40) -> str:
    rows = [r for r in text.splitlines() if r.strip()]
    return "\n".join(rows[-lines:])


def short(sha: str | None) -> str:
    return sha[:7] if sha else "(none)"


def write_github_output(**kv) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        for k, v in kv.items():
            if isinstance(v, bool):
                v = "true" if v else "false"
            f.write(f"{k}={v}\n")


# ---------------------------------------------------------------------------
# engine block and Quarto (exactly as the papers hub)


class EngineBlock:
    """A directory of failing R/Rscript/python/python3/julia, and the
    environment every Quarto subprocess gets."""

    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="hub-build-"))
        self.dir = self.tmp / "no-engines"
        self.dir.mkdir()
        for name in ENGINE_SHIMS:
            p = self.dir / name
            p.write_text("#!/bin/sh\necho 'blocked by the slides hub' >&2\nexit 1\n")
            p.chmod(0o755)
        env = {k: v for k, v in os.environ.items()
               if k in ENGINE_ENV_KEEP or k.startswith(ENGINE_ENV_KEEP_PREFIX)}
        env["PATH"] = f"{self.dir}{os.pathsep}{env.get('PATH', '')}"
        env["QUARTO_R"] = str(self.dir)
        self.env = env

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


class Quarto:
    def __init__(self, root: Path, block: EngineBlock):
        self.root = root
        self.block = block

    def run(self, *args, cwd: Path | None = None, echo: bool = True) -> tuple[int, str]:
        cmd = ["quarto", *args]
        log("$ " + " ".join(cmd))
        try:
            proc = subprocess.Popen(cmd, cwd=cwd or self.root, env=self.block.env,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    text=True, errors="replace")
        except OSError as e:
            return 127, f"can't run quarto: {e}"
        out = []
        for line in proc.stdout:
            out.append(line)
            if echo:
                sys.stderr.write(line)
        proc.stdout.close()
        proc.wait()
        return proc.returncode, "".join(out)


def diagnose(output: str, target: str) -> str:
    """A short message for a failed `quarto render`."""
    text = clean_text(output)
    if any(sign in text for sign in ENGINE_SIGNS):
        doc = None
        for line in text.splitlines():
            if any(sign in line for sign in ENGINE_SIGNS):
                break
            m = PROGRESS.match(line)
            if m:
                doc = m.group(1)
        return f"frozen results missing or out of date for {doc or target}"
    return f"quarto render {target} failed:\n{tail(text)}"


def run_canaries(root: Path, quarto: Quarto) -> str | None:
    """Render each canary outside the project. Returns a fatal message or None."""
    canary_dir = root / "_canary"
    work = quarto.block.tmp / "canaries"
    work.mkdir(exist_ok=True)
    for name in ("r.qmd", "py.qmd", "jl.qmd"):
        src = canary_dir / name
        if not src.is_file():
            return f"canary document _canary/{name} is missing"
        shutil.copy2(src, work / name)
        code, out = quarto.run("render", str(work / name), "--to", "html", cwd=work,
                               echo=False)
        if code == 0:
            return (f"a canary document ran code: _canary/{name} rendered with the "
                    "engines blocked, so frozen results can't be trusted")
        if not any(sign in clean_text(out) for sign in ENGINE_SIGNS):
            return (f"canary _canary/{name} failed, but not because of the engine "
                    f"block, so the block is unproven:\n{tail(clean_text(out), 20)}")
        log(f"canary _canary/{name} failed to render, as it should")
    return None


def toolchain(quarto: Quarto) -> dict:
    out = {"quarto": None, "pandoc": None}
    try:
        p = subprocess.run(["quarto", "--version"], capture_output=True, text=True,
                           env=quarto.block.env)
        out["quarto"] = p.stdout.strip() or None
        p = subprocess.run(["quarto", "pandoc", "--version"], capture_output=True, text=True,
                           env=quarto.block.env)
        m = re.match(r"pandoc\S*\s+(\S+)", p.stdout)
        out["pandoc"] = m.group(1) if m else None
    except OSError:
        pass
    return out


def run_url() -> str | None:
    s, r, i = (os.environ.get(k) for k in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY",
                                            "GITHUB_RUN_ID"))
    return f"{s}/{r}/actions/runs/{i}" if s and r and i else None


# ---------------------------------------------------------------------------
# fetching trees


def git(*args, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-c", "protocol.file.allow=always",
                           "-c", "advice.detachedHead=false",
                           "-c", "init.defaultBranch=main", *args],
                          cwd=cwd, capture_output=True, text=True)


def fetch_url(url: str) -> str:
    """Where a deck is fetched from: HUB_REPO_URL_BASE replaces
    https://github.com, for tests and local rehearsals."""
    base = os.environ.get("HUB_REPO_URL_BASE")
    if base and url.startswith(GITHUB + "/"):
        return base.rstrip("/") + url[len(GITHUB):]
    return url


def download(url: str) -> bytes:
    """The body of a URL (an image from a deck's default branch)."""
    with urllib.request.urlopen(url, timeout=60) as r:
        data = r.read(MAX_SOURCE_IMAGE + 1)
    if len(data) > MAX_SOURCE_IMAGE:
        raise OSError(f"larger than {MAX_SOURCE_IMAGE // (1024 * 1024)} MB")
    return data


class Trees:
    """_cache/trees/<commit>/ (a fetched tree, no .git) and <commit>.json."""

    def __init__(self, root: Path, no_remote: bool):
        self.dir = root / "_cache" / "trees"
        self.no_remote = no_remote

    def cached(self, commit: str) -> Path | None:
        d = self.dir / commit
        return d if d.is_dir() and (self.dir / f"{commit}.json").is_file() else None

    def info(self, commit: str) -> dict:
        try:
            return json.loads((self.dir / f"{commit}.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def fetch(self, url: str, commit: str) -> Path:
        if not isinstance(commit, str) or not syncmod.SHA_RE.match(commit):
            raise DeckError(f"not a commit: {commit!r}")
        hit = self.cached(commit)
        if hit:
            return hit
        src = fetch_url(url or "")
        if self.no_remote and not src.startswith("file://"):
            raise DeckError(f"can't fetch {commit} from {url}: no network (--no-remote)")
        self.dir.mkdir(parents=True, exist_ok=True)
        tmp = self.dir / f"{commit}.tmp"
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir()
        try:
            log(f"fetching {src} at {commit[:12]}")
            for args in (("init", "-q"),
                         ("fetch", "-q", "--depth", "1", src, commit),
                         ("checkout", "-q", "--detach", commit)):
                r = git(*args, cwd=tmp)
                if r.returncode != 0:
                    raise DeckError(f"can't fetch {commit} from {url}: "
                                    f"{tail(r.stderr or r.stdout, 5)}")
            r = git("log", "-1", "--format=%ct", cwd=tmp)
            committed = None
            if r.returncode == 0 and r.stdout.strip().isdigit():
                committed = dt.datetime.fromtimestamp(int(r.stdout.strip()), dt.UTC) \
                    .strftime("%Y-%m-%dT%H:%M:%SZ")
            shutil.rmtree(tmp / ".git")
            dest = self.dir / commit
            shutil.rmtree(dest, ignore_errors=True)
            tmp.rename(dest)
            (self.dir / f"{commit}.json").write_text(
                json.dumps({"committed": committed, "url": url}) + "\n", encoding="utf-8")
            return dest
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def prune(self, keep: set[str]) -> None:
        if not self.dir.is_dir():
            return
        for p in self.dir.iterdir():
            commit = p.name.removesuffix(".json")
            if commit not in keep:
                shutil.rmtree(p) if p.is_dir() else p.unlink()


# ---------------------------------------------------------------------------
# HTML: links and titles


class _Links(html.parser.HTMLParser):
    def __init__(self, attrs=("href", "src", "data-src")):
        super().__init__(convert_charrefs=True)
        self.want = attrs
        self.links = []

    def handle_starttag(self, tag, attrs):
        for k, v in attrs:
            if k in self.want and v:
                self.links.append(v.strip())


SKIP_SCHEMES = ("http:", "https:", "mailto:", "data:", "javascript:", "tel:", "ftp:")


def check_links(site: Path, folder: str, scope_extra=("site_libs", "shared")) -> list[str]:
    """Broken local links from the pages under _site/<folder>/ that point into
    _site/<folder>/, _site/site_libs/ or _site/shared/."""
    site = site.resolve()
    base = site / folder
    scope = [base] + [site / s for s in scope_extra]
    broken = []
    for page in sorted(base.rglob("*.html")):
        p = _Links()
        try:
            p.feed(page.read_text(encoding="utf-8", errors="replace"))
        except Exception:  # noqa: BLE001 - a page we can't parse isn't a broken link
            continue
        for link in p.links:
            low = link.lower()
            if not link or link.startswith(("#", "//", "?")) or low.startswith(SKIP_SCHEMES):
                continue
            if re.match(r"^[a-z][a-z0-9+.-]*:", low) or "${" in link or "{{" in link:
                continue
            path = urllib.parse.unquote(link.split("#", 1)[0].split("?", 1)[0])
            if not path:
                continue
            target = (site / path.lstrip("/")) if path.startswith("/") else (page.parent / path)
            target = Path(os.path.normpath(target))
            if not any(target == s or s in target.parents for s in scope):
                continue
            if target.is_dir():
                target = target / "index.html"
            if not target.exists():
                broken.append(f"{page.relative_to(site).as_posix()} -> {link}")
    return broken


class _Title(html.parser.HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.title = None
        self.heading = None
        self.textarea = []
        self._in = None
        self._buf = []

    def handle_starttag(self, tag, attrs):
        if tag == "title" and self.title is None:
            self._in, self._buf = "title", []
        elif re.fullmatch(r"h[1-6]", tag) and self.heading is None and self._in is None:
            self._in, self._buf = "heading", []
        elif tag == "textarea" and self._in is None:
            self._in, self._buf = "textarea", []

    def handle_endtag(self, tag):
        if self._in == "title" and tag == "title":
            self.title = " ".join("".join(self._buf).split())
            self._in = None
        elif self._in == "heading" and re.fullmatch(r"h[1-6]", tag):
            text = " ".join("".join(self._buf).split())
            if text:
                self.heading = text
            self._in = None
        elif self._in == "textarea" and tag == "textarea":
            self.textarea.append("".join(self._buf))
            self._in = None

    def handle_data(self, data):
        if self._in:
            self._buf.append(data)


def page_title(page: Path) -> str | None:
    """The fallback title of an entry page: its <title> unless it is `index`;
    else its first heading (in a xaringan deck, the first `#` heading of its
    Markdown source)."""
    try:
        text = page.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    p = _Title()
    try:
        p.feed(text)
    except Exception:  # noqa: BLE001
        pass
    if p.title and p.title.strip().lower() != "index":
        return p.title.strip()
    if p.heading:
        return p.heading
    for src in p.textarea:
        for line in src.splitlines():
            m = re.match(r"^#{1,6}\s+(.+?)\s*#*\s*$", line)
            if m:
                return m.group(1).strip()
    return None


def prune_site_index(root: Path) -> None:
    """Drop search.json and sitemap entries of pages that no longer exist."""
    site = root / "_site"
    sj = site / "search.json"
    if sj.is_file():
        try:
            items = json.loads(sj.read_text(encoding="utf-8"))
            keep = [i for i in items
                    if (site / urllib.parse.unquote(i.get("href", "").split("#")[0])).exists()]
            if len(keep) != len(items):
                sj.write_text(json.dumps(keep), encoding="utf-8")
        except (ValueError, AttributeError):
            pass
    sm = site / "sitemap.xml"
    if sm.is_file():
        text = sm.read_text(encoding="utf-8")
        url = stagemod.site_url(root)

        def keep_url(m):
            loc = m.group(2)
            rel = loc[len(url):] if url and loc.startswith(url) else None
            if rel is None or (site / urllib.parse.unquote(rel)).exists():
                return m.group(0)
            return ""
        new = re.sub(r"(<url>\s*<loc>([^<]*)</loc>.*?</url>\s*)", keep_url, text, flags=re.S)
        if new != text:
            sm.write_text(new, encoding="utf-8")


# ---------------------------------------------------------------------------
# files


def tree_files(tree: Path) -> list[str]:
    out = []
    for dirpath, dirnames, filenames in os.walk(tree):
        d = Path(dirpath)
        dirnames[:] = [n for n in dirnames if n != ".git"
                       and not (d == tree and n == "_hub")]
        for n in filenames:
            out.append((d / n).relative_to(tree).as_posix())
    return sorted(out)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def dir_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for n in filenames:
            p = Path(dirpath) / n
            if not p.is_symlink():
                total += p.stat().st_size
    return total


LIB_RE = re.compile(r"(^|/)[^/]+_files/libs/")


def exempt_from_check(rel: str) -> bool:
    """Published files the hub's render isn't expected to reproduce."""
    name = rel.rsplit("/", 1)[-1]
    return (rel.startswith("site_libs/") or LIB_RE.search(rel) is not None
            or rel in ("search.json", "sitemap.xml", "robots.txt", ".nojekyll", "CNAME")
            or name.endswith(".map"))


def copy_published(tree: Path, dest: Path) -> None:
    """A published tree into _site/<slug>/, without _hub/, .nojekyll, CNAME, *.map."""
    if dest.exists():
        shutil.rmtree(dest)
    for dirpath, dirnames, filenames in os.walk(tree, followlinks=False):
        d = Path(dirpath)
        rel = d.relative_to(tree)
        dirnames[:] = [n for n in dirnames if n != ".git" and not (d == tree and n == "_hub")
                       and not (d / n).is_symlink()]
        (dest / rel).mkdir(parents=True, exist_ok=True)
        for n in filenames:
            if (d == tree and n in COPY_SKIP) or n.endswith(".map") or (d / n).is_symlink():
                continue
            shutil.copy2(d / n, dest / rel / n)


def placeholder_html(slug: str, site: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex">
<title>{html.escape(slug)}: temporarily unavailable</title>
<style>body{{font-family:system-ui,sans-serif;max-width:40rem;margin:4rem auto;padding:0 1rem;line-height:1.5}}</style>
</head>
<body>
<h1>Temporarily unavailable</h1>
<p>The slides for <strong>{html.escape(slug)}</strong> can't be shown right now. They will be
back after the next update of this site.</p>
<p><a href="{html.escape(site or '/')}">All talks</a></p>
</body>
</html>
"""


def raw_entry(tree: Path) -> str | None:
    """The main document's output named by a manifest the hub can't use, if
    it is a safe relative path; else None."""
    try:
        m = json.loads((tree / "_hub" / "manifest.json").read_text(encoding="utf-8"))
        out = m["documents"][m["main"]]["output"]
    except (OSError, ValueError, KeyError, TypeError):
        return None
    return out if isinstance(out, str) and stagemod.safe_rel(out) else None


def entry_redirect_html(entry: str) -> str:
    """<slug>/index.html for a deck whose entry page has another name."""
    href = html.escape(urllib.parse.quote(entry))
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Redirecting to {html.escape(entry)}</title>
<meta http-equiv="refresh" content="0; url={href}">
<meta name="robots" content="noindex">
</head>
<body>
<p><a href="{href}">{html.escape(entry)}</a></p>
</body>
</html>
"""


def redirect_html(new: str, site: str) -> str:
    url = f"{site}{new}/"
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Moved to {html.escape(url)}</title>
<meta http-equiv="refresh" content="0; url=../{html.escape(new)}/">
<link rel="canonical" href="{html.escape(url)}">
<meta name="robots" content="noindex">
</head>
<body>
<p>These slides have moved to <a href="../{html.escape(new)}/">{html.escape(url)}</a>.</p>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# metadata


def merged_frontmatter(fm) -> dict:
    """Listing metadata from pins.json's `frontmatter` (decks without a bundle)."""
    if not isinstance(fm, dict):
        return {}
    project = {}
    if fm.get("project"):
        try:
            project = stagemod.load_yaml(fm["project"], "_quarto.yml") or {}
        except stagemod.StageError:
            warn("the talk's _quarto.yml on its default branch isn't readable")
            project = {}
    return stagemod.deck_metadata(project, stagemod.parse_front_matter(fm.get("document")))


def hub_key(meta: dict, slug: str) -> dict:
    h = stagemod.hub_meta(meta)
    if h is None:
        return {}
    if isinstance(meta, dict) and "hub" not in meta:
        warn(f"{slug}: `slides-hub` is the old name of the `hub` key; rename it")
    if not isinstance(h, dict):
        warn(f"{slug}: `hub` must be a map; ignored")
        return {}
    unknown = set(map(str, h)) - HUB_KEYS
    if unknown:
        warn(f"{slug}: unknown key(s) under hub: {', '.join(sorted(unknown))}")
    return h


def listed_of(meta: dict, slug: str) -> bool:
    v = hub_key(meta, slug).get("listed", True)
    if not isinstance(v, bool):
        warn(f"{slug}: hub: listed must be true or false; treated as true")
        return True
    return v


def entry_of(meta: dict, slug: str) -> str:
    v = hub_key(meta, slug).get("entry")
    if v is None:
        return "index.html"
    if not stagemod.safe_rel(v):
        warn(f"{slug}: hub: entry {v!r} isn't a safe relative path; index.html used")
        return "index.html"
    return v


def slug_status(path: str, meta: dict, reserved_extra) -> dict:
    declared = hub_key(meta, path).get("slug")
    out = {"path": path, "declared": None, "mismatch": False, "reason": None}
    if declared is None:
        return out
    out["declared"] = declared if isinstance(declared, str) else str(declared)
    why = syncmod.slug_problem(declared, reserved_extra)
    if why:
        out.update(mismatch=True, reason=f"invalid slug: {why}")
    elif declared != path:
        out.update(mismatch=True, reason=f"declares {declared}, served at {path}")
    return out


def norm_date(v) -> str | None:
    if isinstance(v, dt.datetime):
        return v.date().isoformat()
    if isinstance(v, dt.date):
        return v.isoformat()
    if not isinstance(v, str) or not v.strip():
        return None
    s = v.strip()
    m = re.match(r"^(\d{4})-(\d{2})-(\d{2})", s)
    if m:
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3))).isoformat()
        except ValueError:
            return None
    for fmt in ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y", "%B %d %Y", "%d/%m/%Y",
                "%Y/%m/%d"):
        try:
            return dt.datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def text_of(v) -> str | None:
    if v is None:
        return None
    if isinstance(v, (dt.date, dt.datetime)):
        return v.isoformat()
    if isinstance(v, (str, int, float)):
        s = str(v).strip()
        return s or None
    return None


def author_names(v) -> list[str]:
    if v is None:
        return []
    items = v if isinstance(v, list) else [v]
    out = []
    for a in items:
        if isinstance(a, str) and a.strip():
            out.append(a.strip())
        elif isinstance(a, dict):
            n = a.get("name", a)
            if isinstance(n, str) and n.strip():
                out.append(n.strip())
            elif isinstance(n, dict):
                if isinstance(n.get("literal"), str):
                    out.append(n["literal"].strip())
                else:
                    parts = [n.get("given"), n.get("family")]
                    s = " ".join(str(p).strip() for p in parts if p)
                    if s:
                        out.append(s)
    return out


def deck_path(slug: str, ref) -> str | None:
    """A deck-relative path (image, link) as a site path; URLs unchanged."""
    if not isinstance(ref, str) or not ref.strip():
        return None
    ref = ref.strip()
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", ref) or ref.startswith("//") or ref.startswith("#"):
        return ref
    rel = ref.lstrip("/").removeprefix("./")
    if ".." in rel.split("/"):
        return None
    return f"/{slug}/{rel}"


def site_author(root: Path) -> list[str]:
    try:
        cfg = stagemod.read_yaml_file(root / "_quarto.yml") or {}
    except stagemod.StageError:
        cfg = {}
    names = author_names(cfg.get("author")) if isinstance(cfg, dict) else []
    return names or [SITE_AUTHOR]


def listing_item(root: Path, slug: str, rec: dict, fetch=None,
                 shared: dict | None = None) -> tuple[dict, list[str]]:
    """The talks.yml item of one deck, and the names of the fallbacks used.
    fetch(rel) -> bool gets a deck-relative image the served tree lacks from
    the default branch (Builder.source_image); None: no fetching. shared:
    _data/shared-media.json's map (images moved to /shared/)."""
    meta = rec["metadata"] or {}
    used = []
    citation = meta.get("citation") if isinstance(meta.get("citation"), dict) else {}
    serve_root = rec.get("serve_root")

    title = text_of(citation.get("title")) or text_of(meta.get("pagetitle")) \
        or text_of(meta.get("title"))
    if not title:
        used.append("title")
        page = serve_root / rec["entry"] if serve_root else None
        title = (page_title(page) if page and page.is_file() else None) or slug

    date = norm_date(meta.get("date"))
    if not date:
        used.append("date")
        date = (norm_date(citation.get("event-date")) or norm_date(rec.get("rendered"))
                or norm_date(rec.get("published")))

    shared = shared or {}
    image = pick_image(slug, rec, meta, fetch, shared)
    if not image:
        used.append("image")
        for name in ("preview.png", "preview.jpg", "preview.webp"):
            if f"{slug}/{name}" in shared:
                image = shared[f"{slug}/{name}"]
                break
            if serve_root and (serve_root / name).is_file():
                image = f"/{slug}/{name}"
                break

    authors = author_names(meta.get("author"))
    if not authors:
        used.append("author")
        authors = site_author(root)

    desc = text_of(meta.get("description")) or text_of(meta.get("abstract"))
    cats = meta.get("categories") or meta.get("keywords")
    if isinstance(cats, str):
        cats = [c.strip() for c in cats.split(",") if c.strip()]
    cats = [str(c) for c in cats] if isinstance(cats, list) else []

    links = []
    for link in meta.get("other-links") or [] if isinstance(meta.get("other-links"), list) else []:
        if isinstance(link, dict) and text_of(link.get("text")) and text_of(link.get("href")):
            item = {"text": text_of(link["text"]), "href": deck_path(slug, text_of(link["href"]))}
            for k in ("icon", "rel"):
                if text_of(link.get(k)):
                    item[k] = text_of(link[k])
            if item["href"]:
                links.append(item)

    video = video_of(rec.get("source_metadata")) or video_of(meta)

    repo = syncmod.repo_from_url(rec.get("url"))
    source = f"{GITHUB}/{repo}" if repo else rec.get("url")
    item = {
        "title": title,
        "subtitle": text_of(meta.get("subtitle")),
        "author": authors,
        "date": date,
        "year": int(date[:4]) if date else None,
        "event": text_of(citation.get("event-title")),
        "location": text_of(citation.get("event-place")),
        "kind": text_of(citation.get("genre")),
        "description": desc,
        "categories": cats,
        "image": image,
        "href": f"/{slug}/",
        "path": f"/{slug}/",
        "links": links,
        "video": video,
        "source": source,
        "published": rec.get("published"),
        "form": rec["form"],
    }
    return item, used


def pick_image(slug: str, rec: dict, meta: dict, fetch, shared: dict) -> str | None:
    """The listing image: `image` of the deck's metadata, else of the default
    branch's front matter (it can be added after publishing). A URL is used as
    is; a path if the served tree has it (its /shared/ copy if it was moved
    there: the listing is raw HTML, which shared-media.lua doesn't rewrite),
    else if fetch gets it."""
    serve_root = rec.get("serve_root")
    src = rec.get("source_metadata")
    refs = [meta.get("image"), src.get("image") if isinstance(src, dict) else None]
    for ref in refs:
        path = deck_path(slug, text_of(ref))
        if path is None:
            continue
        if not path.startswith(f"/{slug}/"):
            return path
        rel = path[len(slug) + 2:]
        if f"{slug}/{rel}" in shared:
            return shared[f"{slug}/{rel}"]
        if rel and ((serve_root and (serve_root / rel).is_file()) or (fetch and fetch(rel))):
            return path
    return None


def video_of(meta) -> str | None:
    """`hub: video`, the recording's URL, from a deck's metadata."""
    h = stagemod.hub_meta(meta)
    return text_of(h.get("video")) if isinstance(h, dict) else None


LINK_SCHEMES = ("http", "https", "mailto")
SCHEME_RE = re.compile(r"^\s*([a-zA-Z][a-zA-Z0-9+.-]*):")


def listing_link(ref) -> str | None:
    """`ref` if it may be a link in the listing: http:, https:, mailto: or a
    site path (/… or relative); None otherwise (javascript:, data:, //host…)."""
    if not isinstance(ref, str) or not ref.strip() or any(c in ref for c in "\r\n\t\\"):
        return None
    m = SCHEME_RE.match(ref)
    if m:
        return ref if m.group(1).lower() in LINK_SCHEMES else None
    if ref.startswith("//") or ":" in ref.split("/", 1)[0]:
        return None
    return ref


def filter_links(items: list[dict]) -> int:
    """Drop listing links listing_link refuses (href, image, links[].href,
    in place; `source` is the hub's own) and a `video` that isn't http: or
    https:. Returns how many were dropped."""
    dropped = 0
    for item in items:
        video = item.get("video")
        if video is not None and (listing_link(video) is None
                                  or not re.match(r"\s*https?:", str(video), re.I)):
            item["video"] = None
            dropped += 1
        for key in ("href", "path", "image"):
            if item.get(key) is not None and listing_link(item[key]) is None:
                item[key] = None
                dropped += 1
        links = item.get("links")
        if isinstance(links, list):
            kept = [lk for lk in links
                    if isinstance(lk, dict) and listing_link(lk.get("href")) is not None]
            dropped += len(links) - len(kept)
            item["links"] = kept
    return dropped


def write_talks(root: Path, items: list[dict]) -> list[dict]:
    """Write _data/talks.yml. Fields without a value are left out: Quarto's
    listing fails on a null `date` (1.10.18). Links other than http:, https:,
    mailto: and site paths are dropped, with one warning."""
    dropped = filter_links(items)
    if dropped:
        warn(f"talks.yml: dropped {dropped} link(s) that weren't http:, https:, mailto: "
             "or a site path")
    items = sorted(items, key=lambda i: i.get("date") or "", reverse=True)
    items = [{k: v for k, v in i.items() if v is not None} for i in items]
    data = root / "_data"
    data.mkdir(exist_ok=True)
    (data / "talks.yml").write_text(stagemod.dump_yaml(items) if items else "[]\n",
                                    encoding="utf-8")
    return items


def rewrite_feed(root: Path, items: list[dict]) -> bool:
    """Point each feed item's <link> and <guid> at <site-url><slug>/, matched
    to talks.yml in order and checked by <title>. Returns True if rewritten."""
    feed = root / "_site" / "index.xml"
    if not feed.is_file():
        return False
    url = stagemod.site_url(root)
    text = feed.read_text(encoding="utf-8")
    blocks = list(re.finditer(r"<item>.*?</item>", text, flags=re.S))
    if len(blocks) > len(items):
        warn(f"feed: {len(blocks)} items but {len(items)} listed talks; left as rendered")
        return False

    def title_of(block: str) -> str:
        m = re.search(r"<title>(.*?)</title>", block, flags=re.S)
        t = m.group(1).strip() if m else ""
        m2 = re.fullmatch(r"<!\[CDATA\[(.*)\]\]>", t, flags=re.S)
        t = m2.group(1) if m2 else html.unescape(t)
        return " ".join(t.split())

    out, last = [], 0
    for m, item in zip(blocks, items):
        block = m.group(0)
        if title_of(block) != " ".join(str(item["title"]).split()):
            warn(f"feed: item {title_of(block)!r} doesn't match {item['title']!r}; "
                 "left as rendered")
            return False
        link = html.escape(f"{url}{item['href'].strip('/')}/")
        block = re.sub(r"<link>.*?</link>", f"<link>{link}</link>", block, count=1, flags=re.S)
        block = re.sub(r"<guid([^>]*)>.*?</guid>", lambda g: f"<guid{g.group(1)}>{link}</guid>",
                       block, count=1, flags=re.S)
        out.append(text[last:m.start()] + block)
        last = m.end()
    out.append(text[last:])
    feed.write_text("".join(out), encoding="utf-8")
    return True


def plain_text(s) -> str:
    """`s` on one line, without HTML tags, entities or Markdown marks."""
    s = html.unescape(re.sub(r"</?[a-zA-Z][^>]*>", "", str(s)))
    s = re.sub(r"\[([^\]]+)\]\([^)\s]+\)", r"\1", s)
    s = re.sub(r"(\*\*|\*|`)(?=\S)(.+?)(?<=\S)\1", r"\2", s)
    return " ".join(s.split())


def write_latest(root: Path, items: list[dict]) -> int:
    """Write _site/latest.json, the newest talks for the main site's home page
    (its js/home.js and _scripts/latest.py read it). A malformed item would make
    the home page ignore the file, so those are left out. Returns the number
    written; with none, there is no file."""
    out = root / "_site" / "latest.json"
    url = stagemod.site_url(root)
    latest = []
    for item in sorted(items, key=lambda i: str(i.get("date") or ""), reverse=True):
        date = str(item.get("date") or "")
        title = plain_text(item.get("title") or "")
        event = plain_text(item.get("event") or "")
        kind = plain_text(item.get("kind") or "") or "Talk"
        path = str(item.get("href") or "").strip("/")
        if not (re.fullmatch(r"\d{4}-\d{2}-\d{2}", date) and norm_date(date) and title and path
                and url.startswith("https://")):
            continue
        latest.append({"title": title, "subtitle": f"{kind} at {event}" if event else kind,
                       "date": date, "href": f"{url}{path}/"})
    latest = latest[:MAX_LATEST]
    if not latest:
        out.unlink(missing_ok=True)
        return 0
    out.write_text(json.dumps({"version": 1, "items": latest}, indent=2, ensure_ascii=False)
                   + "\n", encoding="utf-8")
    return len(latest)


def load_redirects(root: Path, slugs, warnings: list[str]) -> dict[str, str]:
    """The valid redirects of the hub's _quarto.yml. Invalid ones are skipped
    with a warning (in `warnings` too, for outcome.json), never fatal: a deck
    always wins over a redirect of the same slug."""
    def skip(msg):
        warn(msg)
        warnings.append(msg)

    try:
        cfg = yaml.safe_load((root / "_quarto.yml").read_text(encoding="utf-8")) \
            if (root / "_quarto.yml").is_file() else {}
    except yaml.YAMLError as e:
        skip(f"invalid redirects: can't read _quarto.yml ({e}); no redirects written")
        return {}
    hub = (cfg or {}).get("hub") if isinstance(cfg, dict) else None
    red = (hub or {}).get("redirects") if isinstance(hub, dict) else None
    if red is None:
        return {}
    if not isinstance(red, dict):
        skip("invalid redirects: `hub: redirects:` must be a map; no redirects written")
        return {}
    red = {str(k): (v if isinstance(v, str) else repr(v)) for k, v in red.items()}
    for old, why in syncmod.redirect_problems(red, set(slugs)).items():
        skip(f"invalid redirect, skipped: {why}")
        del red[old]
    return red


ANALYTICS_MARKER = "<!-- hub-analytics -->"
# Folders of libraries and embedded documents (reveal.js plugins such as the
# speaker view, htmlwidget iframes): never a page someone visits.
ANALYTICS_SKIP_DIRS = {"site_libs", "libs", "plugin", "shared"}
REFRESH = re.compile(rb"<meta[^>]+http-equiv\s*=\s*[\"']?refresh", re.I)
HEAD_END = re.compile(rb"</head\s*>", re.I)
BODY_START = re.compile(rb"<body[\s>]", re.I)


def load_analytics(root: Path, warnings: list[str]) -> str | None:
    """The Plausible script URL in `hub: analytics:` of the hub's _quarto.yml,
    or None. A bad value is skipped with a warning, never fatal."""
    try:
        cfg = yaml.safe_load((root / "_quarto.yml").read_text(encoding="utf-8")) \
            if (root / "_quarto.yml").is_file() else {}
    except yaml.YAMLError:
        return None  # load_redirects already warned
    hub = (cfg or {}).get("hub") if isinstance(cfg, dict) else None
    src = (hub or {}).get("analytics") if isinstance(hub, dict) else None
    if src is None:
        return None
    if not (isinstance(src, str) and re.fullmatch(r"https://[^\s\"'<>]+\.js", src)):
        msg = f"invalid analytics, skipped: {src!r} isn't an https URL of a .js file"
        warn(msg)
        warnings.append(msg)
        return None
    return src


def analytics_html(src: str) -> str:
    """Plausible, started only in the top window: pages loaded in an iframe
    (reveal.js's speaker view, embedded decks) are not counted again."""
    return f"""{ANALYTICS_MARKER}
<script>
if (window.top === window.self) {{
  window.plausible=window.plausible||function(){{(plausible.q=plausible.q||[]).push(arguments)}},plausible.init=plausible.init||function(i){{plausible.o=i||{{}}}};
  plausible.init();
  var s = document.createElement("script");
  s.async = true;
  s.src = {json.dumps(src)};
  document.head.appendChild(s);
}}
</script>
"""


def add_analytics(site: Path, src: str) -> int:
    """Insert the analytics snippet into every page served from `site`: before
    </head>, else before <body>. Skips library folders, `*_files/`, redirect
    pages (counted at their target) and pages that already have it. Returns
    the number of pages changed."""
    snippet = analytics_html(src).encode("utf-8")
    marker = ANALYTICS_MARKER.encode("utf-8")
    n = 0
    for dirpath, dirnames, filenames in os.walk(site):
        # at the top level only the hub's own folders: a deck's slug can be any name
        skip = {"site_libs", "shared"} if Path(dirpath) == site else ANALYTICS_SKIP_DIRS
        dirnames[:] = [d for d in dirnames if d not in skip and not d.endswith("_files")]
        for name in filenames:
            if not name.endswith((".html", ".htm")):
                continue
            page = Path(dirpath) / name
            if page.is_symlink():
                continue
            data = page.read_bytes()
            if marker in data or REFRESH.search(data):
                continue
            m = HEAD_END.search(data) or BODY_START.search(data)
            if not m:
                continue
            page.write_bytes(data[:m.start()] + snippet + data[m.start():])
            n += 1
    return n


# ---------------------------------------------------------------------------
# the build


class Builder:
    def __init__(self, root: Path, pins_doc: dict, quarto: Quarto, no_remote: bool,
                 tools: dict):
        self.root = root
        self.pins = pins_doc
        self.q = quarto
        self.tools = tools
        self.site = root / "_site"
        self.trees = Trees(root, no_remote)
        self.served_json = self.load_served()
        self.unfetchable = 0
        self.shared_hashes: set[str] = set()
        self.reserved_extra = syncmod.root_stems(exclude=pins_doc.get("decks") or {}) \
            if (root / ".git").exists() else set()

    def load_served(self) -> dict:
        try:
            d = json.loads((self.root / "_cache" / "served.json").read_text(encoding="utf-8"))
            return d if isinstance(d, dict) else {}
        except (OSError, ValueError):
            return {}

    def remove_deck(self, slug: str) -> None:
        for p in (self.site / slug, self.root / "_freeze" / slug):
            shutil.rmtree(p, ignore_errors=True)
        staged = self.root / slug
        if staged.is_dir() and (staged / MARKER).is_file():
            shutil.rmtree(staged)

    # -- choosing the commit ------------------------------------------------

    def servable(self, slug: str, deck: dict, commit: str, fetch: bool) -> tuple[Path, dict]:
        """(tree, info) for a commit that can be served; DeckError otherwise.
        info: manifest (or None), manifest_error, metadata, entry."""
        tree = self.trees.fetch(deck.get("url"), commit) if fetch else self.trees.cached(commit)
        if tree is None:
            raise DeckError(f"no cached tree of {short(commit)}")
        manifest, merr = None, None
        try:
            manifest = stagemod.read_manifest(tree)
        except stagemod.StageError as e:
            merr = str(e)
        if manifest is not None:
            meta = manifest.get("metadata") or {}
        else:
            meta = merged_frontmatter(deck.get("frontmatter"))
        if manifest is not None:
            # a bundle's entry is its main document's output; `hub:
            # entry` applies only to unbundled trees
            entry = manifest["documents"][manifest["main"]]["output"]
        elif merr is not None:
            entry = raw_entry(tree) or "index.html"
        else:
            entry = entry_of(meta, slug)
        if not (tree / entry).is_file():
            raise DeckError(f"{short(commit)} has no entry page {entry}")
        return tree, {"manifest": manifest, "manifest_error": merr, "metadata": meta,
                      "entry": entry, "bundle": (tree / "_hub").is_dir()}

    def choose(self, slug: str, deck: dict) -> dict:
        """Pick the commit to serve: target, else current, else cached, else none."""
        target, current = deck.get("target"), deck.get("current")
        rec = {"slug": slug, "served": None, "unservable": None, "tree": None, "info": None}
        reason = None
        if target is None:
            reason = deck.get("target_error") or "the branch head couldn't be resolved"
        else:
            try:
                rec["tree"], rec["info"] = self.servable(slug, deck, target, fetch=True)
                rec["served"] = target
                return rec
            except DeckError as e:
                reason = str(e)
                if "can't fetch" in reason or "no network" in reason or "not a commit" in reason:
                    self.unfetchable += 1
        log(f"{slug}: target {short(target)} can't be served: {reason}")
        tried = {target}
        if current and current not in tried:
            tried.add(current)
            try:
                rec["tree"], rec["info"] = self.servable(slug, deck, current, fetch=True)
                rec.update(served=current, unservable={"reason": reason,
                                                       "served_from": "previous"})
                return rec
            except DeckError as e:
                log(f"{slug}: current {short(current)} can't be served either: {e}")
        last = self.served_json.get(slug)
        if isinstance(last, str) and last not in tried:
            try:
                rec["tree"], rec["info"] = self.servable(slug, deck, last, fetch=False)
                rec.update(served=last, unservable={"reason": reason, "served_from": "cached"})
                return rec
            except DeckError as e:
                log(f"{slug}: cached {short(last)} can't be served: {e}")
        rec["unservable"] = {"reason": reason, "served_from": "placeholder"}
        return rec

    # -- preparing --------------------------------------------------------------

    def prepare(self, slug: str, deck: dict) -> dict:
        rec = self.choose(slug, deck)
        info = rec["info"] or {"manifest": None, "manifest_error": None, "bundle": False,
                               "metadata": merged_frontmatter(deck.get("frontmatter")),
                               "entry": "index.html"}
        rec.update(url=deck.get("url"), repo=deck.get("repo"), metadata=info["metadata"],
                   entry=info["entry"], bundle=info["bundle"], fallback=None,
                   manifest=info["manifest"], form="placeholder", published=None,
                   rendered=None, documents=None, broken_links=[])
        rec["listed"] = listed_of(rec["metadata"], slug)
        # The default branch's front matter, read at every resolve: a bundle's
        # metadata is fixed when the deck is published, but a recording comes
        # later (`hub: video`).
        rec["source_metadata"] = merged_frontmatter(deck.get("frontmatter"))
        rec["source_ref"] = (deck.get("frontmatter") or {}).get("ref")
        if rec["served"] is None:
            return rec
        committed = self.trees.info(rec["served"]).get("committed")
        if rec["served"] == deck.get("target") and deck.get("target_committed"):
            committed = committed or deck.get("target_committed")
        rec["published"] = committed
        pub = self.root / "_published" / slug
        shutil.rmtree(pub, ignore_errors=True)
        shutil.copytree(rec["tree"], pub, symlinks=True)
        rec["tree"] = pub
        rec["form"] = "published"
        if info["manifest_error"]:
            rec["fallback"] = info["manifest_error"]
            return rec
        m = info["manifest"]
        if m is None:
            return rec
        rec["rendered"] = m.get("rendered")
        try:
            staged = stagemod.stage(slug, pub, self.root, commit=rec["served"],
                                    repo=deck.get("repo"), published=committed,
                                    listed=rec["listed"], manifest=m, log=log)
            rec["documents"] = staged["documents"]
            rec["form"] = "staged"
        except stagemod.StageError as e:
            self.remove_deck(slug)
            rec["fallback"] = str(e).removeprefix(f"{slug}: ")
        return rec

    # -- images from the default branch -------------------------------------------

    def source_image(self, slug: str, rec: dict, rel: str) -> bool:
        """Get `rel` (an image the served tree lacks, such as a preview.jpg
        that isn't on gh-pages) from the default branch at the resolved
        commit, into _cache/source-images/<commit>/; copy_source_images puts
        it in _site/<slug>/. False if it can't be had."""
        repo, ref = rec.get("repo"), rec.get("source_ref")
        if not repo or not isinstance(ref, str) or not syncmod.SHA_RE.match(ref) \
                or Path(rel).suffix.lower() not in IMAGE_EXT:
            return False
        cache = self.root / "_cache" / "source-images" / ref / rel
        if not cache.is_file():
            if self.trees.no_remote:
                return False
            url = f"{RAW_GITHUB}/{repo}/{ref}/{urllib.parse.quote(rel)}"
            try:
                data = download(url)
            except OSError as e:
                warn(f"{slug}: can't get {rel} from the default branch: {e}")
                return False
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_bytes(data)
        rec.setdefault("source_images", {})[rel] = cache
        return True

    def copy_source_images(self, recs: dict[str, dict]) -> None:
        for slug, rec in recs.items():
            for rel, cache in (rec.get("source_images") or {}).items():
                dest = self.site / slug / rel
                if not dest.exists():
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(cache, dest)

    # -- shared images ----------------------------------------------------------

    def share_images(self, slugs: list[str]) -> dict:
        by_hash: dict[str, list[tuple[str, str]]] = {}
        for slug in slugs:
            d = self.root / slug
            for p in sorted(d.rglob("*")):
                if p.is_file() and not p.is_symlink() and p.suffix.lower() in IMAGE_EXT:
                    by_hash.setdefault(sha256(p), []).append(
                        (slug, p.relative_to(self.root).as_posix()))
        shared_dir = self.root / "shared"
        shutil.rmtree(shared_dir, ignore_errors=True)
        mapping = {}
        for h, uses in by_hash.items():
            if len({s for s, _ in uses}) < 2:
                continue
            name = f"{h[:12]}-{uses[0][1].rsplit('/', 1)[-1]}"
            shared_dir.mkdir(exist_ok=True)
            if not (shared_dir / name).exists():
                shutil.copy2(self.root / uses[0][1], shared_dir / name)
            for _s, rel in uses:
                mapping[rel] = f"/shared/{name}"
            self.shared_hashes.add(h)
        data = self.root / "_data"
        data.mkdir(exist_ok=True)
        (data / "shared-media.json").write_text(json.dumps(mapping, indent=2, sort_keys=True)
                                                + "\n", encoding="utf-8")
        if mapping:
            log(f"shared images: {len(set(mapping.values()))} files used by several decks")
        return mapping

    # -- rendering and checks ---------------------------------------------------

    def render_deck(self, slug: str, rec: dict) -> None:
        for doc, spec in rec["documents"].items():
            target = f"{slug}/{doc}"
            code, out = self.q.run("render", target, "--to", ",".join(spec["formats"]),
                                   "--use-freezer", "--no-clean")
            if code != 0:
                raise DeckError(diagnose(out, target))
            if not (self.site / slug / spec["output"]).is_file():
                raise DeckError(f"quarto render {target} didn't write {slug}/{spec['output']}")
        missing = []
        for rel in tree_files(rec["tree"]):
            if exempt_from_check(rel) or (self.site / slug / rel).exists():
                continue
            if self.shared_hashes and sha256(rec["tree"] / rel) in self.shared_hashes:
                continue
            missing.append(rel)
        if missing:
            more = f" … and {len(missing) - 10} more" if len(missing) > 10 else ""
            raise DeckError("files of the published deck missing from the hub's render: "
                            + ", ".join(missing[:10]) + more)
        broken = check_links(self.site, slug)
        if broken:
            raise DeckError("broken links:\n" + "\n".join(broken[:50]))

    def render_all(self, recs: dict[str, dict]) -> None:
        for slug, rec in recs.items():
            if rec["form"] != "staged":
                continue
            log(f"== {slug}: rendering {short(rec['served'])}")
            try:
                self.render_deck(slug, rec)
                rec["form"] = "rendered"
            except DeckError as e:
                log(f"{slug}: served as published: {e}")
                self.remove_deck(slug)
                rec["form"] = "published"
                rec["fallback"] = truncate(str(e))

    # -- outcome -----------------------------------------------------------------

    def outcome_entry(self, slug: str, deck: dict, rec: dict, fallbacks: list[str]) -> dict:
        quarto = None
        if rec["form"] == "rendered":
            quarto = self.tools.get("quarto")
        elif rec["form"] == "published" and rec.get("manifest"):
            quarto = rec["manifest"].get("quarto")
        broken = rec["broken_links"]
        if len(broken) > MAX_BROKEN:
            broken = broken[:MAX_BROKEN] + [f"… and {len(broken) - MAX_BROKEN} more"]
        return {
            "form": rec["form"],
            "served": rec["served"],
            "current": deck.get("current"),
            "target": deck.get("target"),
            "bundle": bool(rec["bundle"]) if rec["served"] else False,
            "fallback": rec["fallback"],
            "unservable": rec["unservable"],
            "slug": slug_status(slug, rec["metadata"], self.reserved_extra),
            "listed": rec["listed"],
            "size": dir_size(self.site / slug),
            "quarto": quarto,
            "listing_fallbacks": fallbacks,
            "broken_links": broken,
        }


def render_hub_pages(root: Path, quarto: Quarto) -> str | None:
    for page in HUB_PAGES:
        if not (root / page).is_file():
            continue
        code, out = quarto.run("render", page, "--to", "html", "--use-freezer", "--no-clean")
        if code != 0:
            return f"the hub page {page} failed to render:\n{tail(clean_text(out), 20)}"
    return None


def warm_up(root: Path, quarto: Quarto) -> None:
    """Render one hub page before the first deck (contracts.md, "Render
    order"): on a cold .quarto/, Quarto resolves the hub navbar with a deck's
    --to format, and a format from the deck's extension can't be read there."""
    page = "404.qmd"
    if not (root / page).is_file():
        return
    code, out = quarto.run("render", page, "--to", "html", "--no-clean")
    if code != 0:
        log(f"warning: rendering {page} before the decks failed:\n{tail(clean_text(out), 20)}")


def clean_previous(root: Path, only: str | None) -> None:
    for d in list(root.iterdir()):
        if d.is_dir() and (d / MARKER).is_file() and (only is None or d.name == only):
            shutil.rmtree(d)
            shutil.rmtree(root / "_freeze" / d.name, ignore_errors=True)
    # widget libraries are copied in again by each deck's staging
    shutil.rmtree(root / "_freeze" / "site_libs", ignore_errors=True)
    if only is None:
        shutil.rmtree(root / "_site", ignore_errors=True)
        shutil.rmtree(root / "_published", ignore_errors=True)
    else:
        shutil.rmtree(root / "_site" / only, ignore_errors=True)
        shutil.rmtree(root / "_published" / only, ignore_errors=True)


def load_pins(root: Path, path: str | None) -> dict:
    if path is None:
        sync = Path(__file__).resolve().parent / "sync.py"
        out = root / "pins.json"
        log("no --pins: running sync.py pins-from-tree --offline")
        r = subprocess.run([sys.executable, str(sync), "pins-from-tree", "--offline",
                            "--out", str(out)], cwd=root)
        if r.returncode != 0:
            raise Fatal("sync.py pins-from-tree failed")
        path = str(out)
    try:
        doc = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise Fatal(f"can't read {path}: {e}") from None
    if not isinstance(doc, dict) or not isinstance(doc.get("decks", {}), dict):
        raise Fatal(f"can't read {path}: not a pins object")
    for slug in doc.get("decks") or {}:
        if not syncmod.SLUG_RE.match(slug):
            raise Fatal(f"pins.json: invalid slug {slug!r}")
    return doc


def write_outcome(root: Path, outcome: dict) -> None:
    (root / "outcome.json").write_text(json.dumps(outcome, indent=2) + "\n", encoding="utf-8")


def previous_items(root: Path, keep_out: str) -> list[dict]:
    """talks.yml items of other decks, for --only."""
    try:
        items = yaml.safe_load((root / "_data" / "talks.yml").read_text(encoding="utf-8")) or []
    except (OSError, yaml.YAMLError):
        return []
    return [i for i in items if isinstance(i, dict) and i.get("href") != f"/{keep_out}/"]


def fetch_only(root: Path, args) -> int:
    """`--fetch-only`: fetch each deck's target and current pin into
    _cache/trees/, before any deck code runs (the workflow saves _cache/ next).
    Writes nothing else and starts no Quarto. Exit 1 only if pins.json can't
    be read; a tree that can't be fetched is the build's business."""
    if not args.pins:
        log("--fetch-only needs --pins")
        return 1
    try:
        decks = load_pins(root, args.pins).get("decks") or {}
    except Fatal as e:
        log(f"FATAL: {e}")
        return 1
    trees = Trees(root, args.no_remote)
    fetched = failed = 0
    for slug, deck in decks.items():
        if args.only and slug != args.only:
            continue
        for commit in dict.fromkeys(c for c in (deck.get("target"), deck.get("current")) if c):
            try:
                trees.fetch(deck.get("url"), commit)
                fetched += 1
            except DeckError as e:
                failed += 1
                log(f"{slug}: {e}")
    log(f"--fetch-only: {fetched} tree(s) in _cache/trees/, {failed} not fetched")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--pins")
    ap.add_argument("--only")
    ap.add_argument("--no-remote", action="store_true")
    ap.add_argument("--fetch-only", action="store_true",
                    help="only fetch the trees the build may need into _cache/trees/")
    args = ap.parse_args(argv)
    root = Path.cwd()
    if args.fetch_only:
        return fetch_only(root, args)

    block = EngineBlock()
    quarto = Quarto(root, block)
    tools = toolchain(quarto)
    outcome = {"toolchain": tools, "run_url": run_url(), "fatal": None,
               "built_at": now_iso(), "deploy_ok": False, "unfetchable": 0, "size": 0,
               "warnings": [], "decks": {}}

    def fatal(msg: str) -> int:
        log(f"FATAL: {msg}")
        outcome["fatal"] = msg
        outcome["deploy_ok"] = False
        write_outcome(root, outcome)
        write_github_output(deploy_ok=False, fatal=True)
        return 1

    try:
        try:
            pins_doc = load_pins(root, args.pins)
            decks = pins_doc.get("decks") or {}
            redirects = load_redirects(root, decks, outcome["warnings"])
            analytics = load_analytics(root, outcome["warnings"])
        except Fatal as e:
            return fatal(str(e))
        if args.only and args.only not in decks:
            return fatal(f"--only {args.only}: not in pins.json")

        msg = run_canaries(root, quarto)
        if msg:
            return fatal(msg)

        clean_previous(root, args.only)
        warm_up(root, quarto)
        builder = Builder(root, pins_doc, quarto, args.no_remote, tools)
        todo = [s for s in decks if not args.only or s == args.only]

        recs = {}
        for slug in todo:
            log(f"== {slug}")
            recs[slug] = builder.prepare(slug, decks[slug])
        staged = [d.name for d in root.iterdir() if d.is_dir() and (d / MARKER).is_file()]
        shared = builder.share_images(sorted(staged))
        builder.render_all(recs)
        prune_site_index(root)

        # listing data (as-published decks are read from their trees)
        items = previous_items(root, args.only) if args.only else []
        fallbacks = {}
        for slug, rec in recs.items():
            rec["serve_root"] = (root / "_site" / slug if rec["form"] == "rendered"
                                 else rec["tree"] if rec["form"] == "published" else None)
            if rec["form"] == "rendered":
                main_doc = rec["manifest"]["main"]
                rec["entry"] = rec["documents"][main_doc]["output"]
            item, used = listing_item(
                root, slug, rec,
                fetch=lambda rel, slug=slug, rec=rec: builder.source_image(slug, rec, rel),
                shared=shared)
            fallbacks[slug] = used
            if rec["listed"]:
                items.append(item)
        items = write_talks(root, items)

        msg = render_hub_pages(root, quarto)
        if msg:
            return fatal(msg)
        prune_site_index(root)
        rewrite_feed(root, items)
        log(f"latest.json: {write_latest(root, items)} talks")

        # as-published decks, placeholders, redirects
        site = root / "_site"
        url = stagemod.site_url(root)
        for slug, rec in recs.items():
            if rec["form"] == "published":
                copy_published(rec["tree"], site / slug)
                rec["broken_links"] = check_links(site, slug, scope_extra=())
            if rec["form"] in ("published", "rendered") and rec["entry"] != "index.html":
                index = site / slug / "index.html"
                outputs = {d["output"] for d in (rec["documents"] or {}).values()}
                if (rec["form"] == "rendered" and "index.html" not in outputs) \
                        or not index.exists():
                    index.write_text(entry_redirect_html(rec["entry"]), encoding="utf-8")
            if rec["form"] == "placeholder":
                (site / slug).mkdir(parents=True, exist_ok=True)
                (site / slug / "index.html").write_text(placeholder_html(slug, url),
                                                        encoding="utf-8")
        builder.copy_source_images(recs)
        for old, new in redirects.items():
            (site / old).mkdir(parents=True, exist_ok=True)
            (site / old / "index.html").write_text(redirect_html(new, url), encoding="utf-8")
        if (root / "CNAME").is_file() and not (site / "CNAME").exists():
            shutil.copy2(root / "CNAME", site / "CNAME")
        if analytics:
            log(f"analytics: added to {add_analytics(site, analytics)} pages")

        for slug, rec in recs.items():
            outcome["decks"][slug] = builder.outcome_entry(slug, decks[slug], rec,
                                                           fallbacks[slug])
            log(f"{slug}: {rec['form']} {short(rec['served'])}"
                + (f" ({rec['fallback'].splitlines()[0]})" if rec["fallback"] else "")
                + (f" [unservable: {rec['unservable']['reason']}]" if rec["unservable"] else ""))
        outcome["unfetchable"] = builder.unfetchable
        outcome["size"] = dir_size(site)
        outcome["deploy_ok"] = builder.unfetchable <= MAX_UNFETCHABLE
        if not outcome["deploy_ok"]:
            log(f"{builder.unfetchable} decks couldn't be fetched (more than "
                f"{MAX_UNFETCHABLE}): not fit to deploy")

        # the cache
        served = dict(builder.served_json)
        for slug, rec in recs.items():
            if rec["served"]:
                served[slug] = rec["served"]
        served = {s: c for s, c in served.items() if s in decks}
        (root / "_cache").mkdir(exist_ok=True)
        (root / "_cache" / "served.json").write_text(json.dumps(served, indent=2) + "\n",
                                                    encoding="utf-8")
        keep = set(served.values())
        for d in decks.values():
            keep |= {c for c in (d.get("current"), d.get("target")) if c}
        builder.trees.prune(keep)

        write_outcome(root, outcome)
        write_github_output(deploy_ok=outcome["deploy_ok"], fatal=False)
        return 0
    finally:
        block.cleanup()


if __name__ == "__main__":
    sys.exit(main())
