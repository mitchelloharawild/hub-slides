#!/usr/bin/env python3
"""Report a sync run: issues for decks that need attention, and the run summary.

    scripts/report.py --outcome outcome.json --pins pins.json \
        --repo owner/name [--dry-run]

Reads `outcome.json` (from build.py) and `pins.json` (from sync.py resolve);
see _dev/contracts.md ("Issues (report.py)", "outcome.json").

Issues, labelled `as-published`, `unservable`, `slug` and `size` (each
created if missing), are found by the marker at the end of their body,
`<!-- slides-hub: <label> <slug> -->` (`<!-- slides-hub: size -->`), in any
state; the newest one counts, pull requests are skipped. While a condition
holds, the newest issue is updated if it is open, and a new one is opened if
it is closed or there is none (an issue per deck and label, not per commit).
When it no longer holds, open issues are closed with a comment naming the
run. `fatal` set: issues are left alone. --dry-run: nothing is written.

Exit status: 0 when the hub is fine (decks served as published, unservable
decks and slug mismatches included). 1 for no readable outcome.json, `fatal`,
`deploy_ok` false, or a GitHub failure while writing issues. 2 for an invalid
--repo.

Every GitHub call goes through gh().
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

LABELS = {
    "as-published": ("fbca04", "A deck the hub couldn't render, served as published"),
    "unservable": ("d93f0b", "A deck whose new commit can't be served"),
    "slug": ("c5def5", "A deck whose slides-hub: slug differs from its folder"),
    "size": ("b60205", "The site is close to GitHub Pages' size limit"),
}
MARKER_RE = re.compile(r"<!--\s*slides-hub:\s*(as-published|unservable|slug|size)(?:\s+(\S+))?\s*-->")
REPO_RE = re.compile(r"^[\w.-]+/[\w.-]+$")
MAX_ERROR = 6000
MB = 1024 * 1024
BOT_LOGIN = "github-actions[bot]"   # the author of the hub's own issues
SIZE_OPEN = 900 * MB      # 943718400
SIZE_CLOSE = 850 * MB
SIZE_WARN = 800 * MB


class GhError(Exception):
    """A failed `gh` command."""

    def __init__(self, args, returncode, stderr):
        self.args_ = list(args)
        self.returncode = returncode
        self.stderr = stderr or ""
        super().__init__(f"gh {' '.join(args[:4])} failed ({returncode}): {self.stderr.strip()}")

    @property
    def not_found(self):
        return "HTTP 404" in self.stderr or "Not Found" in self.stderr


def gh(args, input=None):
    """Run `gh` with `args` and return its stdout. The only call to GitHub."""
    proc = subprocess.run(["gh", *args], input=input, capture_output=True, text=True)
    if proc.returncode != 0:
        raise GhError(args, proc.returncode, proc.stderr)
    return proc.stdout


def api(method, path, data=None, paginate=False):
    args = ["api", "-X", method, path]
    if paginate:
        args += ["--paginate", "--slurp"]
    if data is not None:
        args += ["--input", "-"]
    out = gh(args, input=json.dumps(data) if data is not None else None)
    return json.loads(out) if out.strip() else None


# --------------------------------------------------------------------------
# helpers


def load_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def marker(label, slug=None):
    return f"<!-- slides-hub: {label} {slug} -->" if slug else f"<!-- slides-hub: {label} -->"


def short(sha):
    return sha[:7] if sha else "none"


def mb(n):
    return f"{(n or 0) / MB:.1f} MB"


def run_link(outcome):
    env = os.environ
    url = None
    if env.get("GITHUB_RUN_ID") and env.get("GITHUB_REPOSITORY"):
        server = env.get("GITHUB_SERVER_URL", "https://github.com")
        url = f"{server}/{env['GITHUB_REPOSITORY']}/actions/runs/{env['GITHUB_RUN_ID']}"
    url = url or outcome.get("run_url")
    number = env.get("GITHUB_RUN_NUMBER")
    text = f"run #{number}" if number else "run"
    return text, url


def run_ref(outcome):
    text, url = run_link(outcome)
    return f"[{text}]({url})" if url else "a local run"


def fence(text):
    longest = max((len(m) for m in re.findall(r"~+", text)), default=0)
    f = "~" * max(3, longest + 1)
    return f"{f}\n{text}\n{f}"


def truncate(text, limit=MAX_ERROR):
    text = (text or "").strip() or "(no error message)"
    return text if len(text) <= limit else text[:limit] + "\n… (truncated)"


def toolchain_line(outcome):
    tc = outcome.get("toolchain") or {}
    parts = [f"{name} {tc[key]}" for key, name in (("quarto", "Quarto"), ("pandoc", "Pandoc"))
             if tc.get(key)]
    return ", ".join(parts) if parts else "toolchain versions unknown"


def cell(value):
    return str(value).replace("|", "\\|") if value not in (None, "") else "–"


# --------------------------------------------------------------------------
# conditions


def conditions(outcome):
    """{(label, slug or None): True (active) | False (inactive) | None (leave)}
    for every deck in the outcome, and the size."""
    out = {}
    for slug, d in (outcome.get("decks") or {}).items():
        out[("as-published", slug)] = bool(d.get("bundle") and d.get("fallback")
                                           and d.get("form") == "published")
        out[("unservable", slug)] = bool(d.get("unservable"))
        out[("slug", slug)] = bool((d.get("slug") or {}).get("mismatch"))
    size = outcome.get("size") or 0
    out[("size", None)] = True if size > SIZE_OPEN else (False if size < SIZE_CLOSE else None)
    return out


def repo_of(pins, slug):
    return (((pins or {}).get("decks") or {}).get(slug) or {}).get("repo")


def issue_title(label, slug, outcome):
    if label == "as-published":
        return f"{slug} is served as published"
    if label == "unservable":
        return f"{slug}: its latest commit can't be served"
    if label == "slug":
        return f"{slug}: declared slug doesn't match"
    return "The site is close to the GitHub Pages size limit"


def issue_body(label, slug, outcome, pins):
    d = (outcome.get("decks") or {}).get(slug) or {}
    repo = repo_of(pins, slug)
    lines = []
    if label == "as-published":
        lines += [f"**{slug}** has a bundle, but the hub couldn't render commit "
                  f"`{short(d.get('served'))}`, so it is served as published: the author's "
                  "own render, with its own libraries. Each run tries again.", "",
                  "Reason:", "", fence(truncate(d.get("fallback")))]
    elif label == "unservable":
        u = d.get("unservable") or {}
        what = {"previous": f"the previous pin `{short(d.get('served'))}`",
                "cached": f"the cached copy of `{short(d.get('served'))}`",
                "placeholder": "a placeholder page"}.get(u.get("served_from"), "something older")
        lines += [f"**{slug}**'s target `{short(d.get('target'))}` can't be served; the site "
                  f"shows {what} instead. Each run tries again.", "",
                  "Reason:", "", fence(truncate(u.get("reason")))]
    elif label == "slug":
        s = d.get("slug") or {}
        lines += [f"**{slug}** declares `slides-hub: slug: {s.get('declared')}`, but it is "
                  f"served at `{s.get('path')}/`. The deck stays where it is until the front "
                  "matter is corrected or the deck is moved with "
                  f"`python3 scripts/sync.py rename {slug} <new>`.", ""]
        if s.get("reason"):
            lines.append(f"- {s['reason']}")
    else:
        lines += [f"The site is {mb(outcome.get('size'))}, against GitHub Pages' 1 GB limit "
                  "(this issue opens over 900 MB and closes under 850 MB).", "",
                  "Largest decks:", ""]
        decks = sorted((outcome.get("decks") or {}).items(),
                       key=lambda kv: kv[1].get("size") or 0, reverse=True)[:10]
        lines += [f"- {s}: {mb(x.get('size'))}" for s, x in decks]
    lines.append("")
    if repo and label != "size":
        lines.append(f"- Repository: [{repo}](https://github.com/{repo})")
    if label != "size":
        lines += [f"- Served: `{short(d.get('served'))}` ({d.get('form')}); target "
                  f"`{short(d.get('target'))}`; current pin `{short(d.get('current'))}`"]
    lines += ["", f"{toolchain_line(outcome)}, {run_ref(outcome)}.", "",
              "This issue is updated by each run while the condition holds, and closed "
              "once it is resolved.", "", marker(label, slug)]
    return "\n".join(lines)


def close_reason(label, slug, outcome, pins):
    decks = outcome.get("decks") or {}
    if slug is not None and slug not in decks:
        in_pins = pins is not None and slug in (pins.get("decks") or {})
        if pins is not None and not in_pins:
            return f"{slug} is no longer a deck of the hub"
        return None  # not built in this run (--only) or no pins: unknown
    d = decks.get(slug) or {}
    if label == "as-published":
        if d.get("form") == "rendered":
            return f"{slug} is hub-rendered again"
        if not d.get("bundle"):
            return f"{slug}'s served commit has no bundle"
        return f"{slug} is no longer served as published"
    if label == "unservable":
        return f"{slug} is served at its target `{short(d.get('served'))}`"
    if label == "slug":
        return f"{slug}'s declared slug matches its folder"
    return f"the site is {mb(outcome.get('size'))}, under 850 MB"


# --------------------------------------------------------------------------
# issues


class Reporter:
    def __init__(self, repo, outcome, pins, dry_run=False, log=print):
        self.repo = repo
        self.outcome = outcome
        self.pins = pins
        self.dry_run = dry_run
        self.log = log
        self.actions = []
        self.errors = []
        self._labels = set()

    def note(self, kind, text):
        self.actions.append((kind, text))
        self.log(("would " if self.dry_run else "") + text)

    def list_issues(self):
        pages = api("GET", f"repos/{self.repo}/issues?state=all&per_page=100",
                    paginate=True) or []
        items = []
        for page in pages:
            items.extend(page if isinstance(page, list) else [page])
        found = []
        for item in items:
            if "pull_request" in item:
                continue
            if ((item.get("user") or {}).get("login")) != BOT_LOGIN:
                continue  # the marker alone could be copied by anyone
            marks = MARKER_RE.findall(item.get("body") or "")
            if marks:
                label, slug = marks[-1]
                found.append({"number": item["number"], "state": item["state"],
                              "label": label, "slug": slug or None,
                              "title": item.get("title")})
        found.sort(key=lambda i: i["number"])
        return found

    def ensure_label(self, label):
        if label in self._labels or self.dry_run:
            return
        try:
            api("GET", f"repos/{self.repo}/labels/{label}")
        except GhError as e:
            if not e.not_found:
                raise
            color, desc = LABELS[label]
            try:
                api("POST", f"repos/{self.repo}/labels",
                    {"name": label, "color": color, "description": desc})
                self.log(f"created label {label}")
            except GhError as e2:
                if "already_exists" not in e2.stderr and "HTTP 422" not in e2.stderr:
                    raise
        self._labels.add(label)

    def create(self, label, slug):
        title = issue_title(label, slug, self.outcome)
        self.note("create", f"open issue '{title}'")
        if self.dry_run:
            return
        self.ensure_label(label)
        created = api("POST", f"repos/{self.repo}/issues",
                      {"title": title, "body": issue_body(label, slug, self.outcome, self.pins),
                       "labels": [label]})
        if created and created.get("number"):
            self.actions[-1] = ("create", f"opened #{created['number']} '{title}'")

    def update(self, number, label, slug):
        self.note("update", f"update #{number} ({label} {slug or ''})".rstrip())
        if self.dry_run:
            return
        api("PATCH", f"repos/{self.repo}/issues/{number}",
            {"body": issue_body(label, slug, self.outcome, self.pins)})

    def close(self, number, label, slug, reason):
        self.note("close", f"close #{number} ({label} {slug or ''}): {reason}")
        if self.dry_run:
            return
        api("POST", f"repos/{self.repo}/issues/{number}/comments",
            {"body": f"Closing: {reason}. See {run_ref(self.outcome)}."})
        api("PATCH", f"repos/{self.repo}/issues/{number}",
            {"state": "closed", "state_reason": "completed"})

    def sync_issues(self):
        conds = conditions(self.outcome)
        try:
            issues = self.list_issues()
        except GhError as e:
            if not self.dry_run:
                raise
            self.log(f"warning: can't read issues ({e}); assuming there are none")
            self.actions.append(("note", "issues couldn't be read: actions assume none exist"))
            issues = []
        by_key = {}
        for i in issues:
            by_key.setdefault((i["label"], i["slug"]), []).append(i)

        for key, active in conds.items():
            mine = by_key.get(key, [])
            if active:
                newest = mine[-1] if mine else None
                if newest and newest["state"] == "open":
                    self.update(newest["number"], *key)
                else:
                    self.create(*key)
        for key, mine in by_key.items():
            if conds.get(key):
                continue
            if key in conds and conds[key] is None:
                continue  # size between the two thresholds: leave as is
            for i in mine:
                if i["state"] != "open":
                    continue
                why = close_reason(key[0], key[1], self.outcome, self.pins)
                if why:
                    self.close(i["number"], key[0], key[1], why)

    def run(self):
        try:
            self.sync_issues()
        except GhError as e:
            self.errors.append(str(e))
            self.log(f"error: {e}")


# --------------------------------------------------------------------------
# summary


def summary(outcome, pins, reporter, dry_run):
    out = ["## Slides hub", ""]
    if outcome is None:
        out += ["**No readable `outcome.json`:** the build didn't finish. "
                "Nothing was reported on issues.", ""]
        return "\n".join(out)
    out.append(f"Toolchain: {toolchain_line(outcome)}.")
    out.append("")
    if outcome.get("fatal"):
        out += ["**The build stopped:**", "", fence(truncate(outcome["fatal"])), "",
                "Nothing was committed or deployed, and issues were left as they were.", ""]
        return "\n".join(out)

    size = outcome.get("size") or 0
    line = f"Total size: **{mb(size)}**"
    if size >= SIZE_WARN:
        line += " — **warning:** over 800 MB, near GitHub Pages' 1 GB limit"
    out += [line + ".", ""]
    if not outcome.get("deploy_ok", True):
        out += [f"**Not deployed:** {outcome.get('unfetchable')} decks couldn't be fetched "
                "(more than three; probably GitHub). The live site was left as it was.", ""]
    if outcome.get("warnings"):
        out += ["### Hub warnings", ""]
        out += [f"- {' '.join(str(w).split())}" for w in outcome["warnings"]] + [""]

    decks = outcome.get("decks") or {}
    if decks:
        out += ["| Deck | Form | Served | Size | Listed |", "|---|---|---|---|---|"]
        for slug in sorted(decks, key=str.lower):
            d = decks[slug]
            out.append(f"| {slug} | {d.get('form')} | {cell(short(d.get('served')) if d.get('served') else None)} "
                       f"| {mb(d.get('size'))} | {'yes' if d.get('listed', True) else 'no'} |")
        out.append("")
    else:
        out += ["No decks.", ""]

    def section(title, rows):
        if rows:
            out.extend([f"### {title}", ""] + rows + [""])

    section("Served as published", [
        f"<details><summary>{s} (<code>{short(d.get('served'))}</code>)</summary>\n\n"
        f"{fence(truncate(d.get('fallback'), 2000))}\n\n</details>"
        for s, d in sorted(decks.items()) if d.get("form") == "published" and d.get("fallback")])
    section("Unservable", [
        f"- {s}: {d['unservable'].get('reason')}; served {d['unservable'].get('served_from')}"
        + (f" `{short(d.get('served'))}`" if d.get("served") else "")
        for s, d in sorted(decks.items()) if d.get("unservable")])
    section("Slug mismatches", [
        f"- {s}: declares `{(d.get('slug') or {}).get('declared')}`"
        + (f" ({d['slug']['reason']})" if (d.get("slug") or {}).get("reason") else "")
        for s, d in sorted(decks.items()) if (d.get("slug") or {}).get("mismatch")])
    section("Listing fallbacks in use", [
        f"- {s}: {', '.join(d['listing_fallbacks'])}"
        for s, d in sorted(decks.items()) if d.get("listing_fallbacks")])
    section("Not listed", [f"- {s}" for s, d in sorted(decks.items())
                           if d.get("listed") is False])
    section("No declared slug", [f"- {s}" for s, d in sorted(decks.items())
                                 if not (d.get("slug") or {}).get("declared")])
    section("Broken links as published (reported only)", [
        f"- {s}: " + "; ".join(d["broken_links"][:5])
        + (f" (+{len(d['broken_links']) - 5})" if len(d["broken_links"]) > 5 else "")
        for s, d in sorted(decks.items()) if d.get("broken_links")])
    largest = sorted(decks.items(), key=lambda kv: kv[1].get("size") or 0, reverse=True)[:10]
    section("Largest decks", [f"- {s}: {mb(d.get('size'))}" for s, d in largest])

    if pins is None:
        out += ["Warning: no readable `pins.json`; issues of removed decks weren't closed.", ""]
    if reporter is not None:
        out += ["### Issues" + (" (dry run: nothing changed)" if dry_run else ""), ""]
        if reporter.actions:
            out += [f"- {('would ' if dry_run and k in ('create', 'update', 'close') else '')}{t}"
                    for k, t in reporter.actions]
        else:
            out.append("- nothing to do")
        out += [f"- **error:** {e}" for e in reporter.errors]
        out.append("")
    return "\n".join(out)


def write_summary(text):
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if path:
        with open(path, "a", encoding="utf-8") as f:
            f.write(text.rstrip() + "\n")
    else:
        print(text)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--outcome", required=True, type=Path)
    ap.add_argument("--pins", required=True, type=Path)
    ap.add_argument("--repo", required=True)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)

    if not REPO_RE.match(args.repo):
        print(f"error: invalid --repo {args.repo!r} (expected owner/name)", file=sys.stderr)
        return 2
    outcome = load_json(args.outcome)
    if not isinstance(outcome, dict):
        print(f"error: no readable outcome at {args.outcome}", file=sys.stderr)
        write_summary(summary(None, None, None, args.dry_run))
        return 1
    pins = load_json(args.pins)
    if not isinstance(pins, dict):
        print(f"warning: no readable pins at {args.pins}", file=sys.stderr)
        pins = None

    reporter = None
    if not outcome.get("fatal"):
        reporter = Reporter(args.repo, outcome, pins, dry_run=args.dry_run)
        reporter.run()
    write_summary(summary(outcome, pins, reporter, args.dry_run))

    status = 0
    if outcome.get("fatal"):
        print(f"error: build was fatal: {outcome['fatal']}", file=sys.stderr)
        status = 1
    elif not outcome.get("deploy_ok", True):
        print("error: the build isn't fit to deploy (deploy_ok false)", file=sys.stderr)
        status = 1
    if reporter is not None and reporter.errors:
        status = 1
    return status


if __name__ == "__main__":
    sys.exit(main())
