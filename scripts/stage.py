#!/usr/bin/env python3
"""Stage one deck: its bundle's sources become a folder of the hub.

    scripts/stage.py <slug> --tree _published/<slug> [--commit SHA]
                     [--repo owner/name] [--published ISO] [--listed true|false]

The tree is a published commit of the deck (what `quarto publish gh-pages`
left), carrying a bundle: ``_hub/manifest.json`` and ``_hub/source/``. This:

1. copies ``_hub/source/`` to ``<slug>/``, leaving out ``_quarto.yml``,
   ``_freeze/``, ``.git`` and every document Quarto would render that isn't
   one of the manifest's ``documents`` (and a committed output of one of
   them, such as an old ``index.html``);
2. writes ``<slug>/_metadata.yml`` from the talk's ``_quarto.yml`` plus the
   hub fields (see _dev/contracts.md, "Staged metadata", and _dev/building.md,
   "Staging");
3. copies the frozen results to ``_freeze/<slug>/``.

The empty marker file ``<slug>/.hub-staged`` says the folder was made here.
A folder ``<slug>/`` without it is never touched.

Ported from the papers hub's stage.py. No versions, no brands, and the staged
folder isn't made a git repository (the tree has no ``.git``).

Run from the hub's root. Python 3.12, standard library plus PyYAML.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path

import yaml

MARKER = ".hub-staged"
SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")
DOC_SUFFIXES = {".qmd", ".md", ".ipynb", ".rmd", ".rmarkdown"}
METADATA_KEYS = ["pagetitle", "title", "subtitle", "author", "date", "description",
                 "abstract", "categories", "keywords", "image", "citation", "other-links",
                 "hub", "slides-hub"]


class StageError(Exception):
    """A problem with the deck's bundle: the deck is served as published."""


# ---------------------------------------------------------------------------
# YAML that keeps unknown tags (e.g. knitr's !expr) as they are


class _Tagged:
    def __init__(self, tag, value):
        self.tag, self.value = tag, value


class _Loader(yaml.SafeLoader):
    pass


class _Dumper(yaml.SafeDumper):
    pass


def _construct_tagged(loader, tag_suffix, node):
    tag = "!" + tag_suffix
    if isinstance(node, yaml.ScalarNode):
        return _Tagged(tag, loader.construct_scalar(node))
    if isinstance(node, yaml.SequenceNode):
        return _Tagged(tag, loader.construct_sequence(node, deep=True))
    return _Tagged(tag, loader.construct_mapping(node, deep=True))


def _represent_tagged(dumper, data):
    if isinstance(data.value, list):
        return dumper.represent_sequence(data.tag, data.value)
    if isinstance(data.value, dict):
        return dumper.represent_mapping(data.tag, data.value)
    return dumper.represent_scalar(data.tag, data.value)


_Loader.add_multi_constructor("!", _construct_tagged)
_Dumper.add_representer(_Tagged, _represent_tagged)


def load_yaml(text: str, what: str):
    try:
        return yaml.load(text, Loader=_Loader)
    except yaml.YAMLError as e:
        raise StageError(f"can't read {what}: {e}") from None


def dump_yaml(data) -> str:
    return yaml.dump(data, Dumper=_Dumper, sort_keys=False, allow_unicode=True,
                     default_flow_style=False, width=1000)


def read_yaml_file(path: Path, what: str | None = None):
    if not path.is_file():
        return None
    data = load_yaml(path.read_text(encoding="utf-8"), what or str(path))
    return data if data is not None else {}


FRONT_RE = re.compile(r"^---[ \t]*\r?\n(.*?)\r?\n(?:---|\.\.\.)[ \t]*(?:\r?\n|$)", re.S)


def front_matter_text(text: str | None) -> str | None:
    """The YAML text between the first two `---` lines, or None."""
    if text is None:
        return None
    m = FRONT_RE.match(text.lstrip("\ufeff"))
    return m.group(1) if m else None


def parse_front_matter(text: str | None) -> dict:
    """Front matter YAML text -> dict ({} if absent or unreadable)."""
    if not text:
        return {}
    try:
        data = load_yaml(text, "front matter")
    except StageError:
        return {}
    return data if isinstance(data, dict) else {}


def front_matter(path: Path) -> dict:
    """The YAML front matter of a document ({} if none)."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    return parse_front_matter(front_matter_text(text))


def merge(base, over):
    """Merge as Quarto does: maps recursively, lists concatenated, else `over` wins."""
    if isinstance(base, dict) and isinstance(over, dict):
        out = dict(base)
        for k, v in over.items():
            out[k] = merge(base[k], v) if k in base else copy.deepcopy(v)
        return out
    if isinstance(base, list) and isinstance(over, list):
        return list(base) + [v for v in over if v not in base]
    return copy.deepcopy(over)


def deck_metadata(project, front) -> dict:
    """Listing metadata of a deck without a bundle, as bundle.ts would write
    it: the front matter merged over the project (`_quarto.yml` top level and
    `metadata:`), keeping only the listing keys. A `title` stands in for a
    missing `pagetitle` (xaringan decks use `title`)."""
    base = {}
    if isinstance(project, dict):
        base = {k: v for k, v in project.items() if k != "metadata"}
        if isinstance(project.get("metadata"), dict):
            base = merge(base, project["metadata"])
    meta = merge(base, front if isinstance(front, dict) else {})
    out = {k: copy.deepcopy(meta[k]) for k in METADATA_KEYS if k in meta}
    if out.get("pagetitle") in (None, "") and out.get("title"):
        out["pagetitle"] = out["title"]
    return out


# ---------------------------------------------------------------------------
# hub


def hub_root() -> Path:
    return Path.cwd()


def site_url(root: Path) -> str:
    try:
        cfg = read_yaml_file(root / "_quarto.yml") or {}
    except StageError:
        cfg = {}
    url = ((cfg.get("website") or {}).get("site-url") or "") if isinstance(cfg, dict) else ""
    url = str(url)
    if url and not url.endswith("/"):
        url += "/"
    return url


def safe_rel(path) -> bool:
    """A relative path inside a tree: no leading /, no `..`, no backslash, no NUL."""
    if not isinstance(path, str) or not path:
        return False
    if path.startswith("/") or "\\" in path or "\0" in path:
        return False
    return ".." not in path.split("/")


# ---------------------------------------------------------------------------
# the manifest


PROJECT_FILE_RE = re.compile(r"^_quarto(-[^/]*)?\.ya?ml$")


def check_bundle(tree: Path) -> None:
    """Refuse a bundle with symlinks the hub could follow or nested Quarto
    projects (contracts.md, "Amendments after the independent review").
    Raises StageError("symlink in bundle: <path>") or ("nested Quarto
    project: <path>"); paths are relative to the tree."""
    tree = Path(tree)
    for rel in ("_hub", "_hub/source", "_hub/source/_freeze"):
        if (tree / rel).is_symlink():
            raise StageError(f"symlink in bundle: {rel}")
    hub = tree / "_hub"
    if not hub.is_dir():
        return
    top = tree.resolve()
    source = hub / "source"
    for dirpath, dirnames, filenames in os.walk(hub, followlinks=False):
        d = Path(dirpath)
        for name in sorted(dirnames + filenames):
            p = d / name
            rel = p.relative_to(tree).as_posix()
            if p.is_symlink():
                target = Path(os.path.realpath(p))
                if target != top and top not in target.parents:
                    raise StageError(f"symlink in bundle: {rel}")
                continue
            if name in filenames and PROJECT_FILE_RE.match(name) and d != source \
                    and source in d.parents:
                raise StageError(f"nested Quarto project: {rel}")


def project_file(src: Path) -> Path | None:
    """The talk's config, _quarto.yml or _quarto.yaml (not both)."""
    found = [src / n for n in ("_quarto.yml", "_quarto.yaml") if (src / n).is_file()]
    if len(found) > 1:
        raise StageError("invalid bundle: both _quarto.yml and _quarto.yaml in _hub/source")
    return found[0] if found else None


def read_manifest(tree: Path) -> dict | None:
    """The tree's validated manifest; None if it has no bundle (no `_hub/`).

    Raises StageError("invalid manifest: <reason>") for a bundle the hub
    can't use, or check_bundle's errors."""
    hub = tree / "_hub"
    check_bundle(tree)
    if not hub.is_dir():
        return None
    mf = hub / "manifest.json"
    try:
        m = json.loads(mf.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise StageError(f"invalid manifest: can't read _hub/manifest.json ({e.__class__.__name__})") from None
    validate_manifest(m, hub / "source")
    return m


def validate_manifest(m, source: Path) -> None:
    def bad(reason):
        raise StageError(f"invalid manifest: {reason}")

    if not isinstance(m, dict):
        bad("not a JSON object")
    if m.get("schema") != 1:
        bad(f"schema {m.get('schema')!r}, expected 1")
    if m.get("kind") != "bundle":
        bad(f"kind {m.get('kind')!r}, expected \"bundle\"")
    docs = m.get("documents")
    if not isinstance(docs, dict) or not docs:
        bad("documents must be a non-empty object")
    if m.get("main") not in docs:
        bad(f"main {m.get('main')!r} isn't one of the documents")
    if not source.is_dir():
        bad("_hub/source/ is missing")
    for key, spec in docs.items():
        if not safe_rel(key):
            bad(f"unsafe document path {key!r}")
        if not isinstance(spec, dict):
            bad(f"document {key} must be an object")
        if not safe_rel(spec.get("output")):
            bad(f"unsafe output path {spec.get('output')!r} for {key}")
        fmts = spec.get("formats")
        if not isinstance(fmts, list) or not fmts or not all(isinstance(f, str) and f for f in fmts):
            bad(f"formats of {key} must be a non-empty list of names")
        if not (source / key).is_file():
            bad(f"document {key} isn't in _hub/source/")
    if m.get("metadata") is not None and not isinstance(m.get("metadata"), dict):
        bad("metadata must be an object")


# ---------------------------------------------------------------------------
# the talk's _quarto.yml


def check_project(slug: str, cfg: dict) -> dict:
    project = cfg.get("project") or {}
    if not isinstance(project, dict):
        raise StageError(f"{slug}: `project` in _quarto.yml must be a map")
    ptype = project.get("type", "default")
    if ptype not in ("default", "website"):
        raise StageError(f"{slug}: project type `{ptype}` isn't supported by the hub")
    website = cfg.get("website")
    if website is not None:
        if not isinstance(website, dict):
            raise StageError(f"{slug}: `website` in _quarto.yml must be a map")
        for key in ("navbar", "sidebar"):
            if website.get(key):
                raise StageError(f"{slug}: the talk's website has a {key}: served as published")
    return project


def normalise_formats(fmt) -> dict:
    if fmt is None:
        return {}
    if isinstance(fmt, str):
        return {fmt: {}}
    if isinstance(fmt, list):
        return {str(f): {} for f in fmt}
    if isinstance(fmt, dict):
        return {k: (copy.deepcopy(v) if isinstance(v, dict) else {}) for k, v in fmt.items()}
    raise StageError("`format` in _quarto.yml must be a name, a list or a map")


def as_list(v):
    if v is None:
        return []
    return list(v) if isinstance(v, list) else [v]


def is_quarto_document(rel: str) -> bool:
    """A file Quarto would render as a page (ignoring _ and . names)."""
    parts = rel.split("/")
    if any(p.startswith(("_", ".")) for p in parts):
        return False
    return Path(rel).suffix.lower() in DOC_SUFFIXES


# ---------------------------------------------------------------------------
# copying


def copy_sources(src: Path, dest: Path, exclude: set[str], keep) -> None:
    """Copy src to dest, leaving out the paths in `exclude` (relative to src),
    symlinks, and files for which keep(rel) is False."""
    for dirpath, dirnames, filenames in os.walk(src, followlinks=False):
        d = Path(dirpath)
        rel_dir = d.relative_to(src).as_posix()
        rel_dir = "" if rel_dir == "." else rel_dir
        prefix = f"{rel_dir}/" if rel_dir else ""
        dirnames[:] = [n for n in dirnames if prefix + n not in exclude and n != ".git"
                       and not (d / n).is_symlink()]
        (dest / rel_dir).mkdir(parents=True, exist_ok=True)
        for name in filenames:
            rel = prefix + name
            s = d / name
            if rel in exclude or name == ".git" or s.is_symlink() or not keep(rel):
                continue
            shutil.copy2(s, dest / rel)


def copy_freeze(src_freeze: Path, dest_freeze: Path) -> None:
    """Copy a talk's _freeze/, keeping only the libraries its frozen HTML uses."""
    if not src_freeze.is_dir():
        return
    if dest_freeze.exists():
        shutil.rmtree(dest_freeze)
    shutil.copytree(src_freeze, dest_freeze, symlinks=False,
                    ignore=lambda d, names: [n for n in names if (Path(d) / n).is_symlink()])
    for results in dest_freeze.rglob("execute-results"):
        doc_dir = results.parent
        libs = doc_dir / "libs"
        if not libs.is_dir() or not any(results.glob("*.json")):
            continue
        text = "".join(p.read_text(encoding="utf-8", errors="replace")
                       for p in results.glob("*.json"))
        used = set(re.findall(r"_files/libs/([^/\"'\\]+)/", text))
        for lib in libs.iterdir():
            if lib.is_dir() and lib.name not in used:
                shutil.rmtree(lib)


QUARTO_SITE_LIBS = ("revealjs", "clipboard", "bootstrap")
SITE_LIBS_REF = re.compile(r'((?<![\w-])(?:src|href)=\\")site_libs/')
SITE_LIBS_USED = re.compile(r'(?<![\w-])(?:src|href)=\\"site_libs/([^/\\"]+)/')


def _tree_digest(d: Path) -> dict[str, str]:
    return {p.relative_to(d).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(d.rglob("*")) if p.is_file()}


def move_site_libs(slug: str, freeze: Path, hub_libs: Path) -> list[str]:
    """Widget libraries of a website talk (contracts.md, "Widget libraries in
    website talks"): move the staged freeze's site_libs/ out, copy each library
    a frozen result refers to into the hub's _freeze/site_libs/, and point the
    references at it from the document's depth. Returns the libraries copied."""
    libs = freeze / "site_libs"
    if not freeze.is_dir():
        return []
    used: set[str] = set()
    for results in freeze.rglob("execute-results"):
        if libs in results.parents:
            continue
        depth = len(results.parent.relative_to(freeze).parts)
        for j in results.glob("*.json"):
            text = j.read_text(encoding="utf-8")
            used |= set(SITE_LIBS_USED.findall(text))
            new = SITE_LIBS_REF.sub(lambda m: m.group(1) + "../" * depth + "site_libs/", text)
            if new != text:
                j.write_text(new, encoding="utf-8")
    wanted = sorted(n for n in used if n not in QUARTO_SITE_LIBS
                    and not n.startswith("quarto-") and (libs / n).is_dir())
    copy = []
    for name in wanted:
        dest = hub_libs / name
        if not dest.exists():
            copy.append(name)
        elif not dest.is_dir() or _tree_digest(dest) != _tree_digest(libs / name):
            raise StageError(f"{slug}: site_libs conflict: {name}")
    for name in copy:
        shutil.copytree(libs / name, hub_libs / name, symlinks=False,
                        ignore=lambda d, names: [n for n in names if (Path(d) / n).is_symlink()])
    if libs.is_dir():
        shutil.rmtree(libs)
    return copy


def _md5(text: str) -> str:
    return hashlib.md5(text.replace("\r\n", "\n").encode("utf-8")).hexdigest()


def force_unembedded(doc: Path, freeze_dir: Path) -> bool:
    """Turn `embed-resources`/`self-contained` off in a document's own front
    matter, where they win over `_metadata.yml` and over `-M`.

    Quarto's freeze hash is the MD5 of the source file, so a frozen result
    that was fresh for the original source (same hash) gets the new file's
    hash; a stale one stays stale. Returns True if the document changed."""
    try:
        text = doc.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    body = text.lstrip("﻿")
    m = FRONT_RE.match(body)
    if not m:
        return False
    try:
        fm = load_yaml(m.group(1), doc.name)
    except StageError:
        return False
    if not isinstance(fm, dict):
        return False
    changed = False
    for key in ("embed-resources", "self-contained"):
        if fm.get(key) not in (None, False):
            fm[key] = False
            changed = True
    fmts = fm.get("format")
    if isinstance(fmts, dict):
        for spec in fmts.values():
            if isinstance(spec, dict):
                for key in ("embed-resources", "self-contained"):
                    if spec.get(key) not in (None, False):
                        spec[key] = False
                        changed = True
    if not changed:
        return False
    new = "---\n" + dump_yaml(fm) + "---\n" + body[m.end():]
    old_hash, new_hash = _md5(text), _md5(new)
    doc.write_text(new, encoding="utf-8")
    if freeze_dir.is_dir():
        for j in freeze_dir.glob("execute-results/*.json"):
            try:
                data = json.loads(j.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(data, dict) and data.get("hash") == old_hash:
                data["hash"] = new_hash
                j.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return True


# ---------------------------------------------------------------------------
# staging


def hub_meta(meta):
    """A deck's `hub` key. The earlier `slides-hub` key is still read when
    there is no `hub`."""
    if not isinstance(meta, dict):
        return None
    return meta["hub"] if "hub" in meta else meta.get("slides-hub")


def listed_value(meta: dict) -> bool:
    hub = hub_meta(meta)
    v = hub.get("listed", True) if isinstance(hub, dict) else True
    return v if isinstance(v, bool) else True


def stage(slug: str, tree: Path, root: Path | None = None, *, commit: str | None = None,
          repo: str | None = None, published: str | None = None, listed: bool | None = None,
          manifest: dict | None = None, log=None) -> dict:
    """Stage one deck from a published tree with a bundle.

    Returns {"slug", "main", "documents": {doc: {"output", "formats"}}}.
    Raises StageError for anything wrong with the bundle."""
    root = Path(root or hub_root())
    tree = Path(tree)
    log = log or (lambda msg: print(msg, file=sys.stderr))
    if not SLUG_RE.match(slug or ""):
        raise StageError(f"invalid slug {slug!r}")
    if manifest is None:
        try:
            manifest = read_manifest(tree)
        except StageError as e:
            raise StageError(f"{slug}: {e}") from None
        if manifest is None:
            raise StageError(f"{slug}: {tree} has no bundle (_hub/)")
    src = tree / "_hub" / "source"
    docs = manifest["documents"]
    main = manifest["main"]
    meta_in = manifest.get("metadata") or {}

    try:
        check_bundle(tree)
        cfg_file = project_file(src)
    except StageError as e:
        raise StageError(f"{slug}: {e}") from None
    cfg_name = cfg_file.name if cfg_file else "_quarto.yml"
    cfg = (read_yaml_file(cfg_file, cfg_name) if cfg_file else None) or {}
    if not isinstance(cfg, dict):
        raise StageError(f"{slug}: {cfg_name} must be a map")
    project = check_project(slug, cfg)

    dest = root / slug
    if dest.exists() and not (dest / MARKER).is_file():
        raise StageError(f"{slug}/ exists and wasn't made by stage (no {MARKER}): "
                         "refusing to replace it")
    if dest.exists():
        shutil.rmtree(dest)
    freeze = root / "_freeze" / slug
    if freeze.exists():
        shutil.rmtree(freeze)

    # 1. copy the sources
    exclude = {".git", ".quarto", "_freeze", "_quarto.yml", "_quarto.yaml", "_metadata.yml",
               "_metadata.yaml", "_hub", MARKER, "_site"}
    exclude |= {p.name for p in src.glob("_quarto-*.yml")}
    exclude |= {p.name for p in src.glob("_quarto-*.yaml")}
    out_dir = project.get("output-dir")
    if out_dir:
        out_rel = Path(str(out_dir)).as_posix().strip("/").removeprefix("./")
        if out_rel and out_rel != ".":
            exclude.add(out_rel)
    outputs = {spec["output"] for spec in docs.values()}

    def keep(rel: str) -> bool:
        if rel in outputs and rel not in docs:
            return False  # a committed output of an old render
        if is_quarto_document(rel):
            return rel in docs
        return True

    dest.mkdir(parents=True)
    (dest / MARKER).write_text("")
    copy_sources(src, dest, exclude, keep)

    # 2. _metadata.yml
    meta = {k: copy.deepcopy(v) for k, v in cfg.items()
            if k not in ("project", "website", "metadata")}
    if isinstance(cfg.get("metadata"), dict):
        meta = merge(meta, cfg["metadata"])
    for name in ("_metadata.yml", "_metadata.yaml"):
        own = read_yaml_file(src / name, name)
        if isinstance(own, dict):
            meta = merge(meta, own)
    resources = as_list(project.get("resources"))
    if resources:
        meta["resources"] = as_list(meta.get("resources")) + [
            r for r in resources if r not in as_list(meta.get("resources"))]
    execute = meta.get("execute")
    meta["execute"] = dict(execute) if isinstance(execute, dict) else {}
    meta["execute"]["freeze"] = "auto"
    formats = normalise_formats(meta.get("format"))
    for spec in docs.values():
        for f in spec["formats"]:
            formats.setdefault(f, {})
    for f in formats.values():
        f["embed-resources"] = False
        f["self-contained"] = False
    meta["format"] = formats
    meta["search"] = False
    url = site_url(root)
    meta.pop("slides-hub", None)
    own_hub = meta.get("hub") if isinstance(meta.get("hub"), dict) else {}
    # the deck's own `hub:` (its hub's `repo`, `listed`, …) is kept; these are
    # added to it. `source` is the talk's repository: `hub.repo` is the hub's.
    meta["hub"] = {
        **own_hub,
        "slug": slug,
        "source": repo,
        "commit": commit or manifest.get("commit"),
        "published": published,
        "canonical": f"{url}{slug}/",
        "main": main,
    }
    if listed is None:
        listed = listed_value(meta_in)
    if not listed:
        meta["draft"] = True
    else:
        meta.pop("draft", None)
    (dest / "_metadata.yml").write_text(dump_yaml(meta), encoding="utf-8")

    # 3. frozen results
    copy_freeze(src / "_freeze", freeze)
    for name in move_site_libs(slug, freeze, root / "_freeze" / "site_libs"):
        log(f"{slug}: widget library {name} -> _freeze/site_libs/")
    for doc in docs:
        if force_unembedded(dest / doc, freeze / Path(doc).with_suffix("")):
            log(f"{slug}: turned embed-resources off in {doc}'s front matter")
    log(f"staged {tree} -> {slug}/")
    return {"slug": slug, "main": main,
            "documents": {k: {"output": v["output"], "formats": list(v["formats"])}
                          for k, v in docs.items()}}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("slug")
    ap.add_argument("--tree", required=True)
    ap.add_argument("--commit")
    ap.add_argument("--repo")
    ap.add_argument("--published")
    ap.add_argument("--listed", choices=["true", "false"])
    args = ap.parse_args(argv)
    listed = None if args.listed is None else args.listed == "true"
    try:
        result = stage(args.slug, Path(args.tree), commit=args.commit, repo=args.repo,
                       published=args.published, listed=listed)
    except StageError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(f"Staged {args.slug} (main document {result['main']}). Render each document with:")
    for doc, spec in result["documents"].items():
        print(f"  quarto render {args.slug}/{doc} --to {','.join(spec['formats'])} "
              "--use-freezer --no-clean")
    return 0


if __name__ == "__main__":
    sys.exit(main())
