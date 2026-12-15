#!/usr/bin/env python3
"""Report (and optionally delete) files in an old xaringan deck that nothing references.

    prune-deck.py <dir> [--entry index.html] [--apply] [--recompress] [--json]

Reachability starts at the entry page(s) (default: every *.html at the deck
root) and follows src/href/data-src/data-background*/poster/srcset attributes,
CSS url() and @import, markdown links/images (xaringan keeps the slide
source in the HTML), and any quoted string in HTML/CSS/JS/SVG that names an
existing file (relative to the referencing file or to the deck root, URL
decoded, query and fragment dropped). External URLs are ignored. When unsure,
a file is kept: a string ending in "/" that names a directory keeps everything
under it.

Report-only by default. --apply needs <dir> to be a git work tree with no
uncommitted changes there. Never touches .git, CNAME, .nojekyll, _hub, or
git dotfiles. Standard library only; --recompress needs Pillow.
"""
import argparse
import io
import json
import os
import posixpath
import re
import subprocess
import sys
from urllib.parse import unquote

PROTECTED_TOP = {".git", "CNAME", ".nojekyll", "_hub", ".gitignore", ".gitattributes", ".gitmodules"}
TEXT_EXT = {".html", ".htm", ".css", ".js", ".mjs", ".svg", ".json", ".xml"}
PHOTO_EXT = {".jpg", ".jpeg", ".png"}
PHOTO_MIN = 300 * 1024
MAX_SIDE = 1920
JPEG_Q = 82

QUOTED = re.compile(r'"([^"\n\r]{1,600})"|\'([^\'\n\r]{1,600})\'|`([^`\n\r]{1,600})`')
URL_FN = re.compile(r'url\(\s*([^)\s][^)]*?)\s*\)', re.I)
IMPORT = re.compile(r'@import\s+([^;\s]+)', re.I)
ATTR = re.compile(
    r'(?:src|href|data-src|poster|srcset|data-srcset|data-background[\w-]*|data-[\w-]*src)'
    r'\s*=\s*([^\s"\'>=`][^\s"\'>]*)', re.I)
MD_LINK = re.compile(r'\]\(\s*<?([^)\s>]+)')  # markdown links/images: xaringan embeds the slides' markdown in the HTML
SOURCEMAP = re.compile(r'sourceMappingURL=([^\s*]+)')
SPLIT = re.compile(r'[\s,;()]+')


def is_external(s):
    return bool(re.match(r'^(?:[a-z][a-z0-9+.-]*:|//)', s, re.I))


def candidates(text, is_html):
    """Yield raw candidate path strings found in text."""
    for m in QUOTED.finditer(text):
        s = next(g for g in m.groups() if g is not None)
        yield s
        if re.search(r'[\s,]', s):
            yield from SPLIT.split(s)
    for m in URL_FN.finditer(text):
        yield m.group(1).strip("'\" ")
    for m in IMPORT.finditer(text):
        yield m.group(1).strip("'\"")
    for m in SOURCEMAP.finditer(text):
        yield m.group(1)
    if is_html:
        for m in MD_LINK.finditer(text):
            yield m.group(1)
        for m in ATTR.finditer(text):
            yield m.group(1)


def clean(s):
    s = s.strip().strip("'\"")
    if not s or s.startswith("#") or is_external(s):
        return None
    s = re.split(r'[?#]', s, maxsplit=1)[0]
    return s or None


def walk(root):
    files = {}
    for dp, dns, fns in os.walk(root):
        rel_dir = os.path.relpath(dp, root).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""
            dns[:] = [d for d in dns if d not in PROTECTED_TOP]
        for fn in fns:
            if rel_dir == "" and fn in PROTECTED_TOP:
                continue
            files[posixpath.join(rel_dir, fn)] = os.path.join(dp, fn)
    return files


def resolve(raw, base_dir, files, dirs):
    """Return the set of file paths (relative to the deck root) a string refers to."""
    s = clean(raw)
    if s is None:
        return set()
    out = set()
    for variant in {s, unquote(s)}:
        roots = [""] if variant.startswith("/") else [base_dir, ""]
        for r in roots:
            p = posixpath.normpath(posixpath.join(r, variant.lstrip("/")))
            if p.startswith(".."):
                continue
            if p in files:
                out.add(p)
            elif variant.endswith("/") and p in dirs and p != ".":
                out.update(f for f in files if f.startswith(p + "/"))
    return out


def reachable(files, entries):
    dirs = set()
    for f in files:
        d = posixpath.dirname(f)
        while d:
            dirs.add(d)
            d = posixpath.dirname(d)
    seen, stack = set(entries), list(entries)
    while stack:
        f = stack.pop()
        if posixpath.splitext(f)[1].lower() not in TEXT_EXT:
            continue
        try:
            with open(files[f], encoding="utf-8", errors="replace") as fh:
                text = fh.read()
        except OSError:
            continue
        is_html = f.lower().endswith((".html", ".htm", ".svg"))
        base = posixpath.dirname(f)
        for c in candidates(text, is_html):
            for hit in resolve(c, base, files, dirs):
                if hit not in seen:
                    seen.add(hit)
                    stack.append(hit)
    return seen


def recompress_one(path, write):
    """Return the new size in bytes if recompression helps, else None."""
    from PIL import Image, ImageOps
    ext = os.path.splitext(path)[1].lower()
    with Image.open(path) as im:
        im.load()
        if ext in (".jpg", ".jpeg"):
            im = ImageOps.exif_transpose(im)
        if max(im.size) > MAX_SIDE:
            im = im.copy()
            im.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
        buf = io.BytesIO()
        if ext in (".jpg", ".jpeg"):
            if im.mode not in ("RGB", "L"):
                im = im.convert("RGB")
            im.save(buf, "JPEG", quality=JPEG_Q, optimize=True, progressive=True)
        else:
            im.save(buf, "PNG", optimize=True)
    data = buf.getvalue()
    if len(data) >= os.path.getsize(path):
        return None
    if write:
        with open(path, "wb") as fh:
            fh.write(data)
    return len(data)


def git_clean(root):
    """Return None if root is a git work tree with no uncommitted changes, else the reason."""
    def git(*a):
        return subprocess.run(["git", "-C", root, *a], capture_output=True, text=True)
    r = git("rev-parse", "--is-inside-work-tree")
    if r.returncode != 0 or r.stdout.strip() != "true":
        return "not a git work tree"
    r = git("status", "--porcelain", "--", ".")
    if r.returncode != 0:
        return "git status failed"
    if r.stdout.strip():
        return "uncommitted changes in " + root
    return None


def fmt(n):
    return f"{n / 1048576:.2f} MB" if n >= 1048576 else f"{n / 1024:.1f} KB"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Report (and optionally delete) unreferenced files in a deck.")
    ap.add_argument("dir")
    ap.add_argument("--entry", action="append",
                    help="entry page relative to dir (repeatable); default: every *.html at the root")
    ap.add_argument("--apply", action="store_true",
                    help="delete the unreferenced files (needs a clean git work tree)")
    ap.add_argument("--recompress", action="store_true",
                    help="with --apply, recompress referenced photos over 300 KB (needs Pillow)")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)

    root = os.path.abspath(a.dir)
    if not os.path.isdir(root):
        print(f"error: {a.dir} is not a directory", file=sys.stderr)
        return 2
    files = walk(root)
    entries = a.entry or sorted(f for f in files if "/" not in f and f.lower().endswith((".html", ".htm")))
    entries = [posixpath.normpath(e) for e in entries]
    missing = [e for e in entries if e not in files]
    if missing or not entries:
        print("error: entry page(s) not found: " + (", ".join(missing) or "(no *.html at root)"), file=sys.stderr)
        return 2

    keep = reachable(files, entries)
    sizes = {f: os.path.getsize(p) for f, p in files.items()}
    unref = sorted((f for f in files if f not in keep), key=lambda f: (-sizes[f], f))
    unref_total = sum(sizes[f] for f in unref)
    total = sum(sizes.values())

    try:
        import PIL  # noqa: F401
        have_pil, pillow_note = True, None
    except ImportError:
        have_pil, pillow_note = False, "Pillow not installed: recompression skipped (pip install pillow)"
    photos = []
    for f in sorted((f for f in keep if posixpath.splitext(f)[1].lower() in PHOTO_EXT and sizes[f] > PHOTO_MIN),
                    key=lambda f: (-sizes[f], f)):
        new = None
        if have_pil:
            try:
                new = recompress_one(files[f], write=False)
            except Exception as e:  # unreadable image: leave it alone
                pillow_note = (pillow_note or "") + f" [skipped {f}: {e}]"
        photos.append({"path": f, "bytes": sizes[f], "new_bytes": new})
    saved = sum(p["bytes"] - p["new_bytes"] for p in photos if p["new_bytes"])
    result = {
        "dir": root, "entries": entries, "files": len(files), "total_bytes": total,
        "unreferenced": [{"path": f, "bytes": sizes[f]} for f in unref],
        "unreferenced_bytes": unref_total,
        "photos_over_300kb": photos, "recompress_saving_bytes": saved,
        "after_prune_bytes": total - unref_total,
        "after_prune_recompress_bytes": total - unref_total - saved,
        "pillow_note": pillow_note, "applied": False, "actions": [],
    }

    if a.apply:
        why = git_clean(root)
        if why:
            print(f"refusing --apply: {why}. Commit first so the deletion is reviewable and revertible.",
                  file=sys.stderr)
            return 1
        acts = result["actions"]
        for f in unref:
            os.remove(files[f])
            acts.append(f"deleted {f} ({fmt(sizes[f])})")
        for dp, _dns, _fns in os.walk(root, topdown=False):
            if dp != root and not os.listdir(dp):
                os.rmdir(dp)
        if a.recompress:
            if not have_pil:
                acts.append("recompression skipped: Pillow not installed")
            else:
                for p in photos:
                    if p["new_bytes"]:
                        recompress_one(files[p["path"]], write=True)
                        acts.append(f"recompressed {p['path']}: {fmt(p['bytes'])} -> {fmt(p['new_bytes'])}")
        result["applied"] = True

    if a.json:
        print(json.dumps(result, indent=2))
        return 0
    print(f"Deck: {root}\nEntries: {', '.join(entries)}\nFiles: {len(files)}, {fmt(total)}\n")
    print(f"Unreferenced files ({len(unref)}, {fmt(unref_total)}):")
    for f in unref:
        print(f"  {fmt(sizes[f]):>10}  {f}")
    print(f"\nReferenced photos over 300 KB ({len(photos)}):")
    for p in photos:
        n = f"-> {fmt(p['new_bytes'])}" if p["new_bytes"] else ("(no gain)" if have_pil else "")
        print(f"  {fmt(p['bytes']):>10}  {p['path']}  {n}")
    if pillow_note:
        print(f"  note: {pillow_note}")
    print(f"\nSize now:                  {fmt(total)}")
    print(f"After pruning:             {fmt(total - unref_total)}")
    print(f"After pruning+recompress:  {fmt(total - unref_total - saved)}")
    if a.apply:
        print("\nApplied:")
        for x in result["actions"]:
            print("  " + x)
        print("Review with `git status`; revert with `git checkout -- . && git clean -fd`.")
    else:
        print("\nReport only. Re-run with --apply (and --recompress) in a clean git work tree to act.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
