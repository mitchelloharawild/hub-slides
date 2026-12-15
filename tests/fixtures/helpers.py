"""Helpers that turn the fixture decks into published commits and a test hub.

Fixture decks live in tests/fixtures/decks/<deck>/ as talk sources. `publish`
renders one (with the engines blocked, as the author's render of a frozen
deck needs no R) and writes what `quarto publish gh-pages` plus the
slides-hub extension's bundle.ts would leave: the rendered output, plus
`_hub/manifest.json` and `_hub/source/`. `make_repo` commits trees to a
temporary git repository, so builds fetch them from `file://` URLs.

Quarto ignores a project under a hidden folder (such as
.claude/worktrees/...), so every render runs on a copy in a temporary folder.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

FIXTURES = Path(__file__).resolve().parent
DECKS = FIXTURES / "decks"
REPO_ROOT = FIXTURES.parent.parent
SCRIPTS = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))
import stage as stagemod  # noqa: E402

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.org",
    "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.org",
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
}


def git(*args, cwd, env_extra=None):
    env = {**os.environ, **GIT_ENV, **(env_extra or {})}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True,
                          capture_output=True, text=True).stdout.strip()


def engine_env() -> dict:
    """The papers-style engine block for the fixture renders (no R/Python)."""
    tmp = Path(tempfile.mkdtemp(prefix="fixture-noengines-"))
    for name in ("R", "Rscript", "python", "python3", "julia"):
        p = tmp / name
        p.write_text("#!/bin/sh\nexit 1\n")
        p.chmod(0o755)
    env = {k: v for k, v in os.environ.items()
           if k not in ("QUARTO_PYTHON", "QUARTO_JULIA", "RETICULATE_PYTHON", "QUARTO_PROFILE")}
    env["PATH"] = f"{tmp}{os.pathsep}{env.get('PATH', '')}"
    env["QUARTO_R"] = str(tmp)
    return env


_rendered: dict[str, Path] = {}


def author_render(deck: str, work_root: Path) -> Path:
    """The deck rendered by its author (once per deck per work_root): its
    output folder."""
    key = f"{work_root}:{deck}"
    if key in _rendered:
        return _rendered[key]
    work = work_root / f"render-{deck}"
    shutil.copytree(DECKS / deck, work)
    p = subprocess.run(["quarto", "render"], cwd=work, env=engine_env(),
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"fixture render of {deck} failed:\n{p.stdout}\n{p.stderr}")
    _rendered[key] = work / "_site"
    return work / "_site"


def documents_of(src: Path, docs: dict) -> dict:
    return {k: {"output": v[0], "formats": list(v[1])} for k, v in docs.items()}


def publish(deck: str, dest: Path, work_root: Path, *, documents=None, main="index.qmd",
            bundle=True, mutate_source=None, mutate_published=None, manifest_over=None,
            render_from=None) -> Path:
    """Write the published tree of a fixture deck at dest.

    documents: {input: (output, [formats])}, default {"index.qmd": ("index.html",
    ["revealjs"])}. render_from: another fixture deck whose author render is
    used as the published output (to fake a deck whose bundle differs)."""
    documents = documents or {"index.qmd": ("index.html", ["revealjs"])}
    out = author_render(render_from or deck, work_root)
    shutil.copytree(out, dest)
    (dest / ".nojekyll").write_text("")
    if bundle:
        src = dest / "_hub" / "source"
        shutil.copytree(DECKS / deck, src,
                        ignore=shutil.ignore_patterns("_site", ".quarto"))
        if mutate_source:
            mutate_source(src)
        cfg = stagemod.read_yaml_file(src / "_quarto.yml") or {}
        front = stagemod.front_matter(src / main)
        meta = stagemod.deck_metadata(cfg, front)
        if "pagetitle" not in front and "pagetitle" not in cfg:
            meta.pop("pagetitle", None)  # bundle.ts copies, it doesn't fill in
        manifest = {"schema": 1, "kind": "bundle", "generator": "slides-hub 0.1.0",
                    "quarto": "1.9.0", "rendered": "2026-07-09T09:12:44+02:00",
                    "commit": None, "documents": documents_of(src, documents),
                    "main": main, "metadata": meta}
        manifest.update(manifest_over or {})
        (dest / "_hub" / "manifest.json").write_text(json.dumps(manifest, indent=2, default=str))
    if mutate_published:
        mutate_published(dest)
    return dest


def make_repo(dest: Path, trees) -> list[str]:
    """A git repo at dest with one commit per tree (each replaces the whole
    tree). Returns the commits."""
    dest.mkdir(parents=True)
    git("init", "-q", "-b", "gh-pages", cwd=dest)
    shas = []
    for i, tree in enumerate(trees):
        for child in dest.iterdir():
            if child.name != ".git":
                shutil.rmtree(child) if child.is_dir() else child.unlink()
        shutil.copytree(tree, dest, dirs_exist_ok=True, symlinks=True)
        date = f"2026-0{i + 1}-15T10:00:00+00:00"
        git("add", "-A", "-f", ".", cwd=dest)
        git("commit", "-q", "--allow-empty", "-m", f"Publish {i}", cwd=dest,
            env_extra={"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date})
        shas.append(git("rev-parse", "HEAD", cwd=dest))
    return shas


def make_hub(dest: Path) -> Path:
    """The minimal test hub (its own _quarto.yml, index.qmd, filter, canaries)."""
    shutil.copytree(FIXTURES / "hub", dest)
    return dest


def deck_pins(slug, url, current, target, *, repo=None, frontmatter=None, target_error=None,
              branch="gh-pages", committed=None):
    return {"repo": repo or f"owner/{slug}", "url": url, "path": f"_src/{slug}",
            "branch": branch, "source": None, "current": current, "target": target,
            "target_error": target_error, "target_committed": committed,
            "frontmatter": frontmatter}


def write_pins(path: Path, decks: dict, base="0" * 40) -> dict:
    doc = {"base": base, "changed": True, "decks": decks}
    path.write_text(json.dumps(doc, indent=2))
    return doc
