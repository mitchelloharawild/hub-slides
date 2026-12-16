#!/usr/bin/env python3
"""Sync the slides hub's submodule pins with the decks' published branches.

Commands (run from the repository root):

  resolve [--out pins.json]
      .gitmodules + gitlinks + GitHub GraphQL -> pins.json (target = branch head).
  pins-from-tree [--out pins.json] [--offline]
      pins.json with target = current, for local builds.
  apply --pins pins.json --outcome outcome.json [--no-push]
      Record the commit served for each deck served at its target, if it is
      the branch head on GitHub now (queried again, not read from pins.json)
      or an ancestor of it: gitlinks, commit, push.
  add <owner/name> [--branch B] [--source P]
  remove <slug>
  branch <slug> <branch>
  rename <old> <new>
  source <slug> <path|->
      Edit .gitmodules (and the redirects in _quarto.yml) by hand; the change
      is staged in the index, never committed.
  import --from-tree [--dry-run] [--worksheet _dev/slides.draft.yml]
      One-off: move today's root submodules to _src/<folder>, same commits.

The contracts (file formats, outputs, exit codes) are in the hub's developer
notes (_dev/contracts.md). GitHub is only reached through the `gh` CLI, via
the function `gh` below.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import stage as stagemod  # noqa: E402

SRC = "_src"
HUB_CONFIG = "_quarto.yml"
DEFAULT_BRANCH = "gh-pages"
BATCH = 25

SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*$")
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
URL_RE = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)\.git$")
FILE_URL_RE = re.compile(r"^file://.*/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$")
SHA_RE = re.compile(r"^[0-9a-f]{40}$")

RESERVED = {
    "index", "about", "404", "search", "listings", "sitemap", "robots",
    "site_libs", "shared", "cname", "feed", "scripts", "tests", "requirements",
    "readme", "styles", "license",
}

BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"


class HubError(Exception):
    """A hub problem: the command exits non-zero."""


class GhError(HubError):
    """A `gh` call failed."""

    def __init__(self, msg, stdout=""):
        super().__init__(msg)
        self.stdout = stdout


class GhNotFound(GhError):
    """The GitHub API answered 404."""


# --------------------------------------------------------------------------
# Logging and outputs


def log(msg: str) -> None:
    print(msg, file=sys.stderr)


def warn(msg: str) -> None:
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::warning::{msg}", file=sys.stderr)
    else:
        print(f"warning: {msg}", file=sys.stderr)


def set_outputs(**values) -> None:
    """Append key=value lines to $GITHUB_OUTPUT, if it is set."""
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        for key, value in values.items():
            if isinstance(value, bool):
                value = "true" if value else "false"
            f.write(f"{key}={'' if value is None else value}\n")


def write_json(path: str, data) -> None:
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


# --------------------------------------------------------------------------
# GitHub (the only way out to the network)


def gh(args: list[str], input: str | None = None) -> str:
    """Run `gh <args>` and return its stdout. Tests replace this function."""
    try:
        p = subprocess.run(["gh", *args], capture_output=True, text=True, input=input)
    except FileNotFoundError as e:
        raise GhError("the GitHub CLI `gh` is not installed") from e
    if p.returncode != 0:
        err = (p.stderr or p.stdout).strip()
        cls = GhNotFound if "(HTTP 404)" in err else GhError
        raise cls(f"gh {' '.join(args[:2])}: {err}", p.stdout)
    return p.stdout


def gql_str(s: str) -> str:
    """A GraphQL string literal (JSON's escaping is valid GraphQL)."""
    return json.dumps(s)


def graphql(query: str) -> dict:
    """Run a GraphQL query; return `data`. Errors of type NOT_FOUND (a missing
    repository) are tolerated, any other error fails the whole query."""
    try:
        out = gh(["api", "graphql", "-f", f"query={query}"])
    except GhError as e:
        out = e.stdout
        if not out:
            raise
    try:
        doc = json.loads(out)
    except ValueError:
        raise GhError(f"GraphQL answer isn't JSON: {out[:200]!r}") from None
    errors = [e for e in doc.get("errors") or [] if e.get("type") != "NOT_FOUND"]
    if errors or not isinstance(doc.get("data"), dict):
        msg = "; ".join(str(e.get("message")) for e in errors) or "no data"
        raise GhError(f"GraphQL query failed: {msg}")
    return doc["data"]


def gh_api(path: str):
    return json.loads(gh(["api", path]))


# --------------------------------------------------------------------------
# git


def git(*args: str, check: bool = True, input: str | None = None) -> subprocess.CompletedProcess:
    p = subprocess.run(["git", *args], capture_output=True, text=True, input=input)
    if check and p.returncode != 0:
        raise HubError(f"git {' '.join(args)} failed: {(p.stderr or p.stdout).strip()}")
    return p


def git_head() -> str | None:
    p = git("rev-parse", "--verify", "--quiet", "HEAD^{commit}", check=False)
    return p.stdout.strip() if p.returncode == 0 else None


def parse_config_list(text: str) -> dict[str, dict]:
    """`git config -z --list` output -> {name: {var: value}} in file order."""
    subs: dict[str, dict] = {}
    for item in text.split("\0"):
        if not item:
            continue
        key, _, value = item.partition("\n")
        if not key.startswith("submodule."):
            subs.setdefault(None, {})[key] = value  # anything else: invalid
            continue
        rest = key[len("submodule."):]
        name, dot, var = rest.rpartition(".")
        if not dot:
            continue
        subs.setdefault(name, {})[var] = value
    return subs


def read_gitmodules() -> dict[str, dict]:
    """Sections of the working tree's .gitmodules ({} if there is none)."""
    if not Path(".gitmodules").exists():
        return {}
    p = git("config", "-f", ".gitmodules", "-z", "--list", check=False)
    if p.returncode != 0:
        if p.stdout == "" and p.stderr.strip() == "":
            return {}
        raise HubError(f"invalid .gitmodules: {p.stderr.strip()}")
    return parse_config_list(p.stdout)


def read_gitlinks(prefix: str | None = SRC) -> dict[str, str]:
    """{path: commit} of the index's gitlinks (under `prefix`, or all)."""
    args = ["ls-files", "-s", "-z"] + (["--", prefix] if prefix else [])
    links = {}
    for item in git(*args).stdout.split("\0"):
        if not item:
            continue
        meta, _, path = item.partition("\t")
        mode, sha, _stage = meta.split()
        if mode == "160000":
            links[path] = sha
    return links


def root_entries() -> list[tuple[str, str]]:
    """(name, type) of the entries at HEAD's root."""
    head = git_head()
    if head is None:
        return []
    out = git("ls-tree", "-z", head).stdout
    entries = []
    for item in out.split("\0"):
        if item:
            meta, _, name = item.partition("\t")
            entries.append((name, meta.split()[1]))
    return entries


def root_stems(exclude=()) -> set[str]:
    """Stems of names tracked at the hub's root, minus deck folders still
    there before the import (gitlinks) and `exclude`."""
    ex = {e.lower() for e in exclude}
    stems = set()
    for name, typ in root_entries():
        if typ == "commit" or name.lower() in ex:
            continue
        stem = name.split(".", 1)[0].lower()
        if stem:
            stems.add(stem)
    return stems


def staged_paths() -> list[str]:
    return [x for x in git("diff", "--cached", "--name-only", "-z").stdout.split("\0") if x]


# --------------------------------------------------------------------------
# URLs


def repo_from_url(url: str | None) -> str | None:
    for rx in (URL_RE, FILE_URL_RE):
        m = rx.match(url or "")
        if m:
            return f"{m.group(1)}/{m.group(2)}"
    return None


def https_url(repo: str) -> str:
    return f"https://github.com/{repo}.git"


def normalise_legacy_url(url: str) -> str | None:
    """git@ / ssh:// / https GitHub URLs -> https://github.com/<o>/<n>.git."""
    for rx in (r"^git@github\.com:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$",
               r"^ssh://git@github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$",
               r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?/?$"):
        m = re.match(rx, url or "")
        if m:
            return https_url(f"{m.group(1)}/{m.group(2)}")
    return None


# --------------------------------------------------------------------------
# slugs, redirects and .gitmodules


def slug_problem(slug, reserved_extra=frozenset()) -> str | None:
    """Why `slug` isn't a valid slug, or None."""
    if not isinstance(slug, str) or not SLUG_RE.match(slug):
        return f"{slug!r} doesn't match ^[A-Za-z0-9][A-Za-z0-9-]*$"
    if slug.lower() in RESERVED:
        return f"{slug} is reserved"
    if slug.lower() in reserved_extra:
        return f"{slug} is reserved (a name at the hub's root)"
    return None


def load_hub_config() -> dict:
    p = Path(HUB_CONFIG)
    if not p.is_file():
        return {}
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise HubError(f"invalid redirects: can't read {HUB_CONFIG}: {e}")
    return data if isinstance(data, dict) else {}


def load_redirects() -> dict[str, str]:
    hub = load_hub_config().get("slides-hub")
    if hub is None:
        return {}
    if not isinstance(hub, dict):
        raise HubError("invalid redirects: `slides-hub` in _quarto.yml must be a map")
    red = hub.get("redirects")
    if red is None:
        return {}
    if not isinstance(red, dict):
        raise HubError("invalid redirects: `slides-hub: redirects:` must be a map")
    return {str(k): (v if isinstance(v, str) else repr(v)) for k, v in red.items()}


def redirect_problems(redirects: dict[str, str], slugs) -> dict[str, str]:
    """{old: why} for each redirect that breaks the rules: an invalid old slug,
    an old slug that is a deck's (the deck wins), a new slug that isn't a deck."""
    lower = {s.lower() for s in slugs}
    problems = {}
    for old, new in redirects.items():
        why = slug_problem(old)
        if why:
            problems[old] = why
        elif old.lower() in lower:
            problems[old] = f"{old} is a current deck's slug"
        elif new not in slugs:
            problems[old] = f"{old}: {new} isn't a current deck"
    return problems


def warn_redirects(slugs) -> None:
    """Warn about redirects the build will skip. A stale redirect never stops
    a sync (the hand commands refuse to make one)."""
    try:
        redirects = load_redirects()
    except HubError as e:
        warn(f"{e}; the build ignores the redirects")
        return
    for why in redirect_problems(redirects, slugs).values():
        warn(f"invalid redirect, the build skips it: {why}")


def file_urls_allowed() -> bool:
    """file:// URLs in .gitmodules are for tests and rehearsals only."""
    return bool(os.environ.get("HUB_REPO_URL_BASE"))


def load_decks(validate: bool = True) -> dict[str, dict]:
    """The decks of .gitmodules and their pins, checked against the rules of
    _dev/contracts.md (".gitmodules"). Raises HubError("invalid .gitmodules: …").
    Invalid redirects are warnings only (warn_redirects)."""
    subs = read_gitmodules()
    links = read_gitlinks()

    def bad(reason):
        raise HubError(f"invalid .gitmodules: {reason}")

    if None in subs:
        bad(f"unexpected entries {', '.join(sorted(subs[None]))}")
    decks: dict[str, dict] = {}
    for name, cfg in subs.items():
        path = cfg.get("path")
        if path is None:
            bad(f"section {name} has no path")
        if path != f"{SRC}/{name}":
            bad(f"section {name}: path {path} isn't {SRC}/{name}")
        url = cfg.get("url", "")
        if not (URL_RE.match(url) or (FILE_URL_RE.match(url) and file_urls_allowed())):
            bad(f"section {name}: url {url!r} isn't https://github.com/<owner>/<name>.git"
                + (" (file:// URLs need HUB_REPO_URL_BASE set)"
                   if FILE_URL_RE.match(url) else ""))
        if not cfg.get("branch"):
            bad(f"section {name} has no branch")
        source = cfg.get("source")
        if source is not None and not stagemod.safe_rel(source):
            bad(f"section {name}: source {source!r} isn't a safe relative path")
        unknown = set(cfg) - {"path", "url", "branch", "source", "shallow", "update",
                              "ignore", "fetchRecurseSubmodules"}
        if unknown:
            bad(f"section {name}: unknown key(s) {', '.join(sorted(unknown))}")
        decks[name] = {"repo": repo_from_url(url), "url": url, "path": path,
                       "branch": cfg["branch"], "source": source,
                       "current": links.get(path)}
    for path in links:
        slug = path[len(SRC) + 1:]
        if slug not in decks:
            bad(f"gitlink {path} has no section")
    if validate:
        stems = root_stems(exclude=decks)
        seen = {}
        for slug in decks:
            why = slug_problem(slug, stems)
            if why:
                bad(why)
            if slug.lower() in seen:
                bad(f"{slug} and {seen[slug.lower()]} differ only in case")
            seen[slug.lower()] = slug
        warn_redirects(set(decks))
    return decks


def set_config(name: str, var: str, value: str, have: dict | None = None) -> None:
    if (have or {}).get(var) == value:
        return
    git("config", "-f", ".gitmodules", f"submodule.{name}.{var}", value)


def stage_gitmodules() -> None:
    gm = Path(".gitmodules")
    if gm.exists() and not gm.read_text(encoding="utf-8").strip():
        gm.unlink()
        git("rm", "--cached", "--quiet", "--ignore-unmatch", ".gitmodules")
    elif gm.exists():
        git("add", ".gitmodules")


def print_commit(msg: str) -> None:
    print("Staged. Review with `git diff --cached`, then commit:")
    print(f"  git commit -m {json.dumps(msg)}")


# --------------------------------------------------------------------------
# GraphQL: branch heads and front matter


def source_files(source: str | None) -> list[str]:
    return [source] if source else ["index.qmd", "index.Rmd"]


def repo_fields(branch: str | None, files: list[str], manifest_ref: str | None = None) -> str:
    parts = ["defaultBranchRef { name target { oid } }"]
    if branch:
        parts.append(f"ref(qualifiedName: {gql_str('refs/heads/' + branch)}) "
                     "{ target { oid ... on Commit { committedDate } } }")
    parts.append(f"project: object(expression: {gql_str('HEAD:_quarto.yml')}) "
                 "{ ... on Blob { text } }")
    for i, f in enumerate(files):
        parts.append(f"f{i}: object(expression: {gql_str('HEAD:' + f)}) "
                     "{ __typename ... on Blob { text } }")
    if manifest_ref:
        parts.append(f"manifest: object(expression: {gql_str(manifest_ref + ':_hub/manifest.json')}) "
                     "{ ... on Blob { text } }")
    return " ".join(parts)


def repo_query(alias: str, repo: str, fields: str) -> str:
    owner, name = repo.split("/", 1)
    return f"{alias}: repository(owner: {gql_str(owner)}, name: {gql_str(name)}) {{ {fields} }}"


def frontmatter_from(node: dict, files: list[str], label: str) -> dict:
    """pins.json's `frontmatter` from a repository node."""
    dref = node.get("defaultBranchRef") or {}
    project = (node.get("project") or {}).get("text")
    found, document = None, None
    for i, f in enumerate(files):
        blob = node.get(f"f{i}")
        if blob is None:
            continue
        found = f
        text = blob.get("text")
        if text is None:
            warn(f"{label}: {f} is too large or not text; no front matter")
        else:
            document = stagemod.front_matter_text(text)
            if document is None:
                warn(f"{label}: {f} has no front matter")
        break
    if found is None:
        warn(f"{label}: none of {', '.join(files)} on the default branch")
    return {"ref": (dref.get("target") or {}).get("oid"), "default_branch": dref.get("name"),
            "source": found, "document": document, "project": project}


def query_decks(decks: dict[str, dict], with_heads: bool) -> dict[str, dict]:
    """{slug: {target, target_error, target_committed, frontmatter}} from one
    GraphQL query per BATCH decks."""
    slugs = list(decks)
    out: dict[str, dict] = {}
    for start in range(0, len(slugs), BATCH):
        chunk = slugs[start:start + BATCH]
        parts = []
        for i, slug in enumerate(chunk):
            d = decks[slug]
            if not d.get("repo"):
                continue
            fields = repo_fields(d["branch"] if with_heads else None, source_files(d["source"]))
            parts.append(repo_query(f"d{i}", d["repo"], fields))
        data = graphql("query { " + " ".join(parts) + " }") if parts else {}
        for i, slug in enumerate(chunk):
            d = decks[slug]
            node = data.get(f"d{i}")
            res = {"target": None, "target_error": None, "target_committed": None,
                   "frontmatter": None}
            if node is None:
                res["target_error"] = f"repository {d.get('repo') or d['url']} not found"
            else:
                res["frontmatter"] = frontmatter_from(node, source_files(d["source"]), slug)
                if with_heads:
                    ref = node.get("ref")
                    if ref is None:
                        res["target_error"] = f"branch {d['branch']} not found in {d['repo']}"
                    else:
                        res["target"] = ref["target"]["oid"]
                        res["target_committed"] = ref["target"].get("committedDate")
            out[slug] = res
    return out


# --------------------------------------------------------------------------
# resolve / pins-from-tree


def build_pins(decks: dict[str, dict], *, from_tree: bool, offline: bool) -> dict:
    if from_tree and offline:
        info = {s: {"frontmatter": None} for s in decks}
    else:
        info = query_decks(decks, with_heads=not from_tree)
    out, changed = {}, False
    for slug, d in decks.items():
        i = info[slug]
        entry = {"repo": d["repo"], "url": d["url"], "path": d["path"], "branch": d["branch"],
                 "source": d["source"], "current": d["current"]}
        if from_tree:
            entry.update(target=d["current"],
                         target_error=None if d["current"] else "no pin yet",
                         target_committed=None)
        else:
            entry.update(target=i["target"], target_error=i["target_error"],
                         target_committed=i["target_committed"])
        entry["frontmatter"] = i["frontmatter"]
        if entry["target"] is None or entry["target"] != entry["current"]:
            changed = True
        if not from_tree:
            cur = (d["current"] or "(none)")[:7]
            tgt = (entry["target"] or f"(unresolved: {entry['target_error']})")[:60]
            log(f"{slug}: {cur} -> {tgt[:7] if entry['target'] else tgt}")
        out[slug] = entry
    return {"base": git_head(), "changed": changed, "decks": out}


def cmd_resolve(args) -> int:
    pins = build_pins(load_decks(), from_tree=False, offline=False)
    write_json(args.out, pins)
    log(f"wrote {args.out}: changed={'true' if pins['changed'] else 'false'}")
    set_outputs(changed=pins["changed"])
    return 0


def cmd_pins_from_tree(args) -> int:
    pins = build_pins(load_decks(), from_tree=True, offline=args.offline)
    write_json(args.out, pins)
    return 0


# --------------------------------------------------------------------------
# apply


def load_outcome(path: str) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict) or not isinstance(data.get("decks", {}), dict):
            raise ValueError("not an outcome object")
        return data
    except (OSError, ValueError) as e:
        warn(f"can't read {path} ({e}); keeping every deck at its current pin")
        return None


def live_heads(decks: dict[str, dict]) -> dict[str, str | None]:
    """{slug: the branch head on GitHub now, or None}, one GraphQL query per
    BATCH decks. `apply` asks itself: pins.json's `target` isn't trusted."""
    slugs = [s for s in decks if decks[s].get("repo")]
    out: dict[str, str | None] = {s: None for s in decks}
    for start in range(0, len(slugs), BATCH):
        chunk = slugs[start:start + BATCH]
        parts = [repo_query(f"d{i}", decks[s]["repo"],
                            f"ref(qualifiedName: {gql_str('refs/heads/' + decks[s]['branch'])}) "
                            "{ target { oid } }")
                 for i, s in enumerate(chunk)]
        data = graphql("query { " + " ".join(parts) + " }")
        for i, slug in enumerate(chunk):
            ref = (data.get(f"d{i}") or {}).get("ref") or {}
            oid = (ref.get("target") or {}).get("oid")
            out[slug] = oid if isinstance(oid, str) and SHA_RE.match(oid) else None
    return out


def candidate(slug: str, deck: dict, pin_deck: dict, result: dict) -> str | None:
    """The served commit if it could become the deck's pin, before asking
    GitHub; else None."""
    served = result.get("served")
    if not isinstance(served, str) or not SHA_RE.match(served):
        return None
    if served != result.get("target"):
        return None
    if served == deck["current"]:
        return None
    if pin_deck.get("url") != deck["url"] or pin_deck.get("path") != deck["path"]:
        warn(f"{slug}: pins.json doesn't match .gitmodules (url or path); pin kept")
        return None
    return served


def new_pin(slug: str, deck: dict, pin_deck: dict, result: dict,
            head: str | None) -> str | None:
    """The commit to record for one deck, or None to keep its pin.

    `served` is recorded only if it equals `head`, the branch head apply
    queried itself, or is an ancestor of it."""
    served = candidate(slug, deck, pin_deck, result)
    if served is None:
        return None
    if head is None:
        warn(f"{slug}: can't read the head of {deck['repo']}'s {deck['branch']}; pin kept")
        return None
    if served == head:
        return served
    repo = deck["repo"]
    try:
        cmp = gh_api(f"repos/{repo}/compare/{served}...{head}")
    except GhNotFound:
        warn(f"{slug}: {served[:7]} isn't on {repo}'s {deck['branch']}; pin kept")
        return None
    if cmp.get("status") in ("identical", "ahead"):
        return served
    warn(f"{slug}: {served[:7]} isn't an ancestor of {deck['branch']} head {head[:7]} "
         f"({cmp.get('status')}); pin kept")
    return None


def commit_message(changes: list[tuple[str, str | None, str]]) -> str:
    lines = [f"{slug}: {(old or '(none)')[:7] if old else '(none)'} -> {new[:7]}"
             for slug, old, new in changes]
    subject = f"Update {changes[0][0]}" if len(changes) == 1 else "Sync decks"
    return subject + "\n\n" + "\n".join(lines) + "\n"


def git_identity_args() -> list[str]:
    args = []
    if git("config", "user.name", check=False).returncode != 0:
        args += ["-c", f"user.name={BOT_NAME}"]
    if git("config", "user.email", check=False).returncode != 0:
        args += ["-c", f"user.email={BOT_EMAIL}"]
    return args


def cmd_apply(args) -> int:
    try:
        return _apply(args)
    except HubError:
        set_outputs(superseded=False, committed=False, head=git_head() or "")
        raise


def _apply(args) -> int:
    decks = load_decks()
    try:
        with open(args.pins, encoding="utf-8") as f:
            pins = json.load(f)
    except (OSError, ValueError) as e:
        raise HubError(f"can't read {args.pins}: {e}")

    head = git_head()
    if head != pins.get("base"):
        log(f"main moved since {pins.get('base')} (now {head}): superseded, nothing applied")
        set_outputs(superseded=True, committed=False, head=head or "")
        return 0

    outcome = load_outcome(args.outcome)
    usable = outcome is not None and not outcome.get("fatal") and outcome.get("deploy_ok", True)
    if outcome is not None and not usable:
        log("the build was fatal or not fit to deploy: every pin stays")
    results = (outcome or {}).get("decks") or {}
    pin_decks = pins.get("decks") or {}

    todo = {slug: deck for slug, deck in decks.items()
            if usable and slug in results and slug in pin_decks
            and candidate(slug, deck, pin_decks[slug], results[slug] or {})}
    heads = live_heads(todo) if todo else {}
    changes = []
    for slug, deck in todo.items():
        new = new_pin(slug, deck, pin_decks[slug], results[slug] or {}, heads.get(slug))
        if new:
            changes.append((slug, deck["current"], new))

    other = [p for p in staged_paths()]
    if other:
        raise HubError(f"the index already has staged changes: {', '.join(other[:5])}")
    if not changes:
        log("nothing to commit: every deck stays at its recorded pin")
        set_outputs(superseded=False, committed=False, head=head or "")
        return 0
    for slug, _old, new in changes:
        git("update-index", "--add", "--cacheinfo", f"160000,{new},{decks[slug]['path']}")

    msg = commit_message(changes)
    git(*git_identity_args(), "commit", "--quiet", "-F", "-", input=msg)
    new_head = git_head()
    log(msg.splitlines()[0] + f" ({new_head})")

    if not args.no_push:
        branch = git("symbolic-ref", "--short", "-q", "HEAD", check=False).stdout.strip()
        if not branch:
            raise HubError("can't push: HEAD is detached")
        p = git("push", "--quiet", "origin", f"HEAD:refs/heads/{branch}", check=False)
        if p.returncode != 0:
            f = git("fetch", "--quiet", "origin", branch, check=False)
            remote = git("rev-parse", "--verify", "--quiet", "FETCH_HEAD", check=False).stdout.strip()
            if f.returncode == 0 and remote and remote != head:
                log(f"push rejected: {branch} moved to {remote}; superseded")
                set_outputs(superseded=True, committed=False, head=new_head)
                return 0
            raise HubError(f"git push failed: {p.stderr.strip()}")
    set_outputs(superseded=False, committed=True, head=new_head)
    return 0


# --------------------------------------------------------------------------
# hand edits: add, remove, branch, rename, source


def check_new_slug(slug: str, decks: dict[str, dict], ignore: str | None = None) -> None:
    why = slug_problem(slug, root_stems(exclude=decks))
    if why:
        raise HubError(f"refused: {why}")
    for other in decks:
        if other != ignore and other.lower() == slug.lower():
            raise HubError(f"refused: {slug} is already a deck ({other})")
    for old, target in load_redirects().items():
        if old.lower() == slug.lower() and not (ignore and target == ignore):
            # renaming back (`rename b a` where `a: b` exists) is allowed
            raise HubError(f"refused: {slug} is a redirect's old slug (see `slides-hub: "
                           "redirects:` in _quarto.yml)")


def clean_index_check() -> None:
    other = [p for p in staged_paths() if p not in (".gitmodules", HUB_CONFIG)
             and not p.startswith(SRC + "/")]
    if other:
        raise HubError(f"the index already has other staged changes: {', '.join(other[:5])}")


def cmd_add(args) -> int:
    if not REPO_RE.match(args.repo):
        raise HubError(f"invalid repo {args.repo!r}: expected owner/name")
    decks = load_decks()
    clean_index_check()
    branch = args.branch or DEFAULT_BRANCH
    url = https_url(args.repo)
    for slug, d in decks.items():
        if d["repo"] and d["repo"].lower() == args.repo.lower() and d["branch"] == branch:
            raise HubError(f"refused: {args.repo} {branch} is already the deck {slug}")
    if args.source is not None and not stagemod.safe_rel(args.source):
        raise HubError(f"invalid source {args.source!r}: a relative path inside the repo")
    files = source_files(args.source)
    fields = repo_fields(branch, files, manifest_ref=f"refs/heads/{branch}")
    data = graphql("query { " + repo_query("d0", args.repo, fields) + " }")
    node = data.get("d0")
    if node is None:
        raise HubError(f"repository {args.repo} not found")
    if node.get("ref") is None:
        raise HubError(f"branch {branch} not found in {args.repo}")

    slug, where = None, None
    text = (node.get("manifest") or {}).get("text")
    if text:
        try:
            m = json.loads(text)
            slug = (((m.get("metadata") or {}).get("slides-hub")) or {}).get("slug")
            where = "the manifest at the head of " + branch
        except (ValueError, AttributeError):
            warn("the branch's _hub/manifest.json isn't readable; trying the front matter")
    if slug is None:
        fm = frontmatter_from(node, files, args.repo)
        project = stagemod.parse_front_matter(fm["project"]) if fm["project"] else {}
        try:
            project = stagemod.load_yaml(fm["project"], "_quarto.yml") if fm["project"] else {}
        except stagemod.StageError:
            project = {}
        meta = stagemod.deck_metadata(project, stagemod.parse_front_matter(fm["document"]))
        slug = (meta.get("slides-hub") or {}).get("slug") if isinstance(
            meta.get("slides-hub"), dict) else None
        where = f"the front matter of {fm['source']} on {fm['default_branch']}"
    if slug is None:
        raise HubError(f"refused: {args.repo} declares no `slides-hub: slug` (looked in the "
                       f"manifest at the head of {branch}, and the front matter of "
                       f"{' or '.join(files)} on the default branch)")
    if not isinstance(slug, str):
        raise HubError(f"refused: the declared slug {slug!r} isn't a string")
    check_new_slug(slug, decks)
    name = slug
    set_config(name, "path", f"{SRC}/{slug}")
    set_config(name, "url", url)
    set_config(name, "branch", branch)
    if args.source:
        set_config(name, "source", args.source)
    set_config(name, "shallow", "true")
    stage_gitmodules()
    log(f"{slug}: from {where}; the next run pins it")
    print_commit(f"Add {slug}")
    return 0


def require_deck(decks, slug):
    if slug not in decks:
        raise HubError(f"no deck {slug} in .gitmodules")
    return decks[slug]


def cmd_remove(args) -> int:
    decks = load_decks()
    clean_index_check()
    d = require_deck(decks, args.slug)
    # redirects to the deck go with it (an `x: <slug>` left behind names no deck)
    redirects = load_redirects()
    cfg = Path(HUB_CONFIG)
    edited, dropped = None, []
    if args.slug in redirects.values():
        edited, dropped = drop_redirects(cfg.read_text(encoding="utf-8"), args.slug)
        check_edited(edited, {k: v for k, v in redirects.items() if v != args.slug})
    git("config", "-f", ".gitmodules", "--remove-section", f"submodule.{args.slug}")
    if d["current"]:
        git("update-index", "--force-remove", "--", d["path"])
    stage_gitmodules()
    if edited is not None:
        cfg.write_text(edited, encoding="utf-8")
        git("add", HUB_CONFIG)
        log(f"dropped the redirect(s) to {args.slug}: {', '.join(dropped)}")
    if Path(d["path"]).exists() and any(Path(d["path"]).iterdir()):
        log(f"note: {d['path']} is still checked out; delete it by hand if you like")
    print_commit(f"Remove {args.slug}")
    return 0


def cmd_branch(args) -> int:
    decks = load_decks()
    clean_index_check()
    d = require_deck(decks, args.slug)
    if not d["repo"]:
        raise HubError(f"{args.slug}: can't tell its repository from {d['url']}")
    data = graphql("query { " + repo_query("d0", d["repo"], repo_fields(args.branch, [])) + " }")
    node = data.get("d0")
    if node is None:
        raise HubError(f"repository {d['repo']} not found")
    if node.get("ref") is None:
        raise HubError(f"branch {args.branch} not found in {d['repo']}")
    set_config(args.slug, "branch", args.branch, {"branch": d["branch"]})
    stage_gitmodules()
    print_commit(f"Follow {args.branch} for {args.slug}")
    return 0


def cmd_source(args) -> int:
    decks = load_decks()
    clean_index_check()
    d = require_deck(decks, args.slug)
    if args.path == "-":
        if d["source"] is not None:
            git("config", "-f", ".gitmodules", "--unset", f"submodule.{args.slug}.source")
    else:
        if not stagemod.safe_rel(args.path):
            raise HubError(f"invalid source {args.path!r}: a relative path inside the repo")
        set_config(args.slug, "source", args.path, {"source": d["source"]})
    stage_gitmodules()
    print_commit(f"Set the source of {args.slug}" if args.path != "-"
                 else f"Remove the source of {args.slug}")
    return 0


def move_gitlink(old_path: str, new_path: str, sha: str | None) -> None:
    """Move a gitlink in the index (and its checkout, if there is one)."""
    old = Path(old_path)
    if sha is None:
        return
    if (old / ".git").exists():
        Path(new_path).parent.mkdir(parents=True, exist_ok=True)
        git("mv", old_path, new_path)  # git moves the checkout and fixes its gitfile
        return
    git("update-index", "--force-remove", "--", old_path)
    git("update-index", "--add", "--cacheinfo", f"160000,{sha},{new_path}")
    if old.is_dir() and not any(old.iterdir()):
        old.rmdir()
    Path(new_path).mkdir(parents=True, exist_ok=True)


REDIRECT_ENTRY = re.compile(r"^(\s+)([^\s:#][^:#]*?)\s*:\s*([^\s#]+)\s*(#.*)?$")


def redirect_block(lines: list[str]):
    """Where `slides-hub: redirects:` is in `lines` (of _quarto.yml):
    (hub_i, end, red_i, entries), the line of `slides-hub:` (None if absent),
    the end of its block, the line of `redirects:` (None if absent) and the
    lines of its `old: new` entries. An empty flow map (`redirects: {}`) is
    rewritten in `lines` as an empty block map."""
    hub_i = next((i for i, l in enumerate(lines) if re.match(r"^slides-hub\s*:\s*(#.*)?$", l)),
                 None)
    if hub_i is None:
        return None, len(lines), None, []
    # the block: following lines that are indented, blank or comments
    end = hub_i + 1
    while end < len(lines) and (not lines[end].strip() or lines[end][0] in " \t"
                                or lines[end].lstrip().startswith("#")):
        end += 1
    while end > hub_i + 1 and not lines[end - 1].strip():
        end -= 1
    red_i = None
    for i in range(hub_i + 1, end):
        m = re.match(r"^(\s+)redirects\s*:\s*\{\s*\}\s*(#.*)?$", lines[i])
        if m:  # an empty flow map, as the shipped _quarto.yml has
            lines[i] = f"{m.group(1)}redirects:" + (f"  {m.group(2)}" if m.group(2) else "")
        if re.match(r"^\s+redirects\s*:\s*(#.*)?$", lines[i]):
            red_i = i
            break
        if re.match(r"^\s+redirects\s*:", lines[i]):
            raise HubError("can't edit `slides-hub: redirects:` in _quarto.yml: write it as "
                           "a block map (one `old: new` per line)")
    if red_i is None:
        return hub_i, end, None, []
    red_indent = len(lines[red_i]) - len(lines[red_i].lstrip())
    entries = []
    for j in range(red_i + 1, end):
        line = lines[j]
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if len(line) - len(line.lstrip()) <= red_indent:
            break
        if not REDIRECT_ENTRY.match(line):
            raise HubError(f"can't edit `slides-hub: redirects:` in _quarto.yml (line {j + 1})")
        entries.append(j)
    return hub_i, end, red_i, entries


def entry_key_value(line: str) -> tuple[str, str]:
    m = REDIRECT_ENTRY.match(line)
    return m.group(2).strip().strip("\"'"), m.group(3).strip().strip("\"'")


def edit_redirects(text: str, old: str, new: str) -> str:
    """`text` of _quarto.yml with `old: new` added to `slides-hub: redirects:`,
    existing `x: old` rewritten to `x: new`, and `new: new` dropped. Line based,
    so the rest of the file and its comments stay as they are."""
    lines = text.splitlines()
    hub_i, end, red_i, entries = redirect_block(lines)
    if hub_i is None:
        if lines and lines[-1].strip():
            lines.append("")
        lines += ["slides-hub:", "  redirects:", f"    {old}: {new}"]
        return "\n".join(lines) + "\n"
    if red_i is None:
        child = next((re.match(r"^(\s+)", lines[i]).group(1) for i in range(hub_i + 1, end)
                      if lines[i].strip() and not lines[i].lstrip().startswith("#")), "  ")
        lines[hub_i + 1:hub_i + 1] = [f"{child}redirects:", f"{child}{child}{old}: {new}"]
        return "\n".join(lines) + "\n"
    red_indent = len(lines[red_i]) - len(lines[red_i].lstrip())
    entry_indent = (REDIRECT_ENTRY.match(lines[entries[0]]).group(1) if entries
                    else " " * (red_indent + 2))
    drop = []
    for k in entries:
        m = REDIRECT_ENTRY.match(lines[k])
        key, value = entry_key_value(lines[k])
        if value == old:
            if key == new:
                drop.append(k)
            else:
                lines[k] = f"{m.group(1)}{key}: {new}" + (f"  {m.group(4)}" if m.group(4) else "")
        elif key == old:
            drop.append(k)  # replaced below
    insert_at = (entries[-1] + 1) if entries else red_i + 1
    lines.insert(insert_at, f"{entry_indent}{old}: {new}")
    for k in sorted(drop, reverse=True):
        del lines[k]
    return "\n".join(lines) + "\n"


def drop_redirects(text: str, target: str) -> tuple[str, list[str]]:
    """`text` of _quarto.yml without the `x: target` entries of `slides-hub:
    redirects:`, and the old slugs dropped. Line based, as edit_redirects."""
    lines = text.splitlines()
    _, _, _, entries = redirect_block(lines)
    drop = [k for k in entries if entry_key_value(lines[k])[1] == target]
    dropped = [entry_key_value(lines[k])[0] for k in drop]
    for k in reversed(drop):
        del lines[k]
    return "\n".join(lines) + "\n", dropped


def check_edited(edited: str, want: dict[str, str]) -> None:
    """Refuse unless `edited` (_quarto.yml) reads back with exactly the
    redirects `want`."""
    try:
        got = ((yaml.safe_load(edited) or {}).get("slides-hub") or {}).get("redirects") or {}
    except yaml.YAMLError as e:
        raise HubError(f"editing _quarto.yml would make it invalid YAML ({e}); nothing changed")
    if {str(k): v for k, v in got.items()} != want:
        raise HubError(f"editing the redirects in _quarto.yml went wrong (got {got}, expected "
                       f"{want}); nothing changed")


def cmd_rename(args) -> int:
    old, new = args.old, args.new
    decks = load_decks()
    clean_index_check()
    d = require_deck(decks, old)
    if old == new:
        raise HubError("the new slug is the old one")
    if old.lower() == new.lower():
        # slugs are unique case-insensitively, so the redirect old -> new
        # would name the deck itself
        raise HubError(f"{new} differs from {old} only in letter case: refused (slugs "
                       "are case-insensitive)")
    check_new_slug(new, decks, ignore=old)
    # redirects after the rename
    redirects = load_redirects()
    want = {}
    for k, v in redirects.items():
        v = new if v == old else v
        if k != v and k != old:
            want[k] = v
    want[old] = new
    want.pop(new, None)
    cfg = Path(HUB_CONFIG)
    text = cfg.read_text(encoding="utf-8") if cfg.is_file() else ""
    edited = edit_redirects(text, old, new)
    check_edited(edited, want)
    new_path = f"{SRC}/{new}"
    move_gitlink(d["path"], new_path, d["current"])
    # git mv may have rewritten the old section's path already
    git("config", "-f", ".gitmodules", "--rename-section", f"submodule.{old}", f"submodule.{new}")
    set_config(new, "path", new_path)
    stage_gitmodules()
    cfg.write_text(edited, encoding="utf-8")
    git("add", HUB_CONFIG)
    print_commit(f"Rename {old} to {new}")
    return 0


# --------------------------------------------------------------------------
# import --from-tree


DEFAULT_WORKSHEET = "_dev/slides.draft.yml"


def load_worksheet(path: str | None) -> dict[str, dict]:
    if not path:
        return {}
    p = Path(path)
    if not p.is_file() and path == DEFAULT_WORKSHEET:
        # _dev/ is untracked, so a git worktree lacks it: use the main checkout's
        common = git("rev-parse", "--path-format=absolute", "--git-common-dir",
                     check=False).stdout.strip()
        if common:
            alt = Path(common).parent / DEFAULT_WORKSHEET
            if alt.is_file():
                p = alt
    if not p.is_file():
        raise HubError(f"worksheet {path} not found")
    log(f"worksheet: {p}")
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as e:
        raise HubError(f"can't read worksheet {path}: {e}")
    out = {}
    for e in (data.get("decks") or []) if isinstance(data, dict) else []:
        if isinstance(e, dict) and isinstance(e.get("slug"), str):
            out[e["slug"]] = e
    return out


def import_plan(worksheet: dict[str, dict]) -> tuple[list[dict], list[str], list[str], list[str]]:
    """(plan, errors, dropped sections, folders committed directly)."""
    subs = read_gitmodules()
    subs.pop(None, None)
    links = {p: s for p, s in read_gitlinks(prefix=None).items() if not p.startswith(SRC + "/")}
    existing = read_gitlinks()
    errors, dropped, plan = [], [], []
    by_path: dict[str, list[str]] = {}
    for name, cfg in subs.items():
        if "path" not in cfg:
            dropped.append(f"[submodule \"{name}\"]: no path")
            continue
        by_path.setdefault(cfg["path"], []).append(name)
    for path, names in by_path.items():
        if path not in links and not path.startswith(SRC + "/"):
            dropped.append(f"[submodule \"{names[0]}\"]: no gitlink at {path}")
    seen: dict[str, str] = {}
    for path, sha in links.items():
        names = by_path.get(path, [])
        if len(names) != 1:
            errors.append(f"gitlink {path} has {len(names)} sections in .gitmodules "
                          f"({', '.join(names) or 'none'})")
            continue
        cfg = subs[names[0]]
        slug = path
        if "/" in slug:
            errors.append(f"gitlink {path} isn't at the hub's root")
            continue
        why = slug_problem(slug)
        if why:
            errors.append(f"{path}: {why}")
            continue
        if slug.lower() in seen:
            errors.append(f"{slug} and {seen[slug.lower()]} differ only in case")
            continue
        seen[slug.lower()] = slug
        new_path = f"{SRC}/{slug}"
        if new_path in existing:
            errors.append(f"{new_path} exists already")
            continue
        url = normalise_legacy_url(cfg.get("url", ""))
        if url is None:
            errors.append(f"{path}: url {cfg.get('url')!r} isn't a GitHub URL")
            continue
        ws = worksheet.get(slug) or {}
        if worksheet and not ws:
            warn(f"{slug}: not in the worksheet; branch {DEFAULT_BRANCH}")
        if ws.get("repo") and ws["repo"].lower() != repo_from_url(url).lower():
            errors.append(f"{slug}: the worksheet says {ws['repo']}, .gitmodules says "
                          f"{repo_from_url(url)}")
            continue
        branch = ws.get("branch") or DEFAULT_BRANCH
        source = ws.get("source")
        if source is not None and not stagemod.safe_rel(source):
            errors.append(f"{slug}: worksheet source {source!r} isn't a safe relative path")
            continue
        plan.append({"slug": slug, "old_path": path, "new_path": new_path, "commit": sha,
                     "url": url, "branch": branch, "source": source,
                     "legacy_name": names[0], "legacy_url": cfg.get("url")})
    if not links:
        errors.append("no gitlinks outside _src/: nothing to import")
    committed = []
    for name, typ in root_entries():
        if typ == "tree" and not name.startswith((".", "_")):
            if git("cat-file", "-e", f"HEAD:{name}/index.html", check=False).returncode == 0:
                committed.append(name)
    return plan, errors, dropped, committed


def print_plan(plan, dropped, committed) -> None:
    rows = [("slug", "old path", "new path", "commit", "url", "branch", "source")]
    for p in plan:
        rows.append((p["slug"], p["old_path"], p["new_path"], p["commit"], p["url"],
                     p["branch"], p["source"] or "-"))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip())
    print(f"\n{len(plan)} submodules to move.")
    for d in dropped:
        print(f"dropped legacy section: {d}")
    for c in committed:
        print(f"folder committed directly, not a submodule (left as is): {c}/")


def cmd_import(args) -> int:
    if not args.from_tree:
        raise HubError("import needs --from-tree")
    worksheet = load_worksheet(args.worksheet)
    plan, errors, dropped, committed = import_plan(worksheet)
    if errors:
        for e in errors:
            log(f"error: {e}")
        raise HubError(f"import stopped, nothing changed: {len(errors)} problem(s)")
    print_plan(plan, dropped, committed)
    if args.dry_run:
        print("\n--dry-run: nothing changed.")
        return 0
    other = [p for p in staged_paths()]
    if other:
        raise HubError(f"the index already has staged changes: {', '.join(other[:5])}")
    for p in plan:
        move_gitlink(p["old_path"], p["new_path"], p["commit"])
    Path(".gitmodules").write_text("", encoding="utf-8")
    for p in sorted(plan, key=lambda p: p["slug"].lower()):
        name = p["slug"]
        set_config(name, "path", p["new_path"])
        set_config(name, "url", p["url"])
        set_config(name, "branch", p["branch"])
        if p["source"]:
            set_config(name, "source", p["source"])
        set_config(name, "shallow", "true")
    stage_gitmodules()
    after = read_gitlinks()
    wrong = [p["slug"] for p in plan if after.get(p["new_path"]) != p["commit"]]
    left = [p for p in read_gitlinks(prefix=None) if not p.startswith(SRC + "/")]
    if wrong or left:
        raise HubError(f"import went wrong (commits differ: {wrong}; left at the root: "
                       f"{left}); undo with `git reset -q HEAD -- . && git checkout -- .gitmodules`")
    load_decks()  # the result must pass the rules
    print_commit("Move the decks' submodules to _src/")
    return 0


# --------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="sync.py", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("resolve", help=".gitmodules + branch heads -> pins.json")
    p.add_argument("--out", default="pins.json")
    p.set_defaults(func=cmd_resolve)

    p = sub.add_parser("pins-from-tree", help="pins.json with target = current")
    p.add_argument("--out", default="pins.json")
    p.add_argument("--offline", action="store_true", help="don't call GitHub")
    p.set_defaults(func=cmd_pins_from_tree)

    p = sub.add_parser("apply", help="record the pins of decks served at their target")
    p.add_argument("--pins", required=True)
    p.add_argument("--outcome", required=True)
    p.add_argument("--no-push", action="store_true")
    p.set_defaults(func=cmd_apply)

    p = sub.add_parser("add", help="add a deck (a .gitmodules section, no pin yet)")
    p.add_argument("repo")
    p.add_argument("--branch")
    p.add_argument("--source")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("remove", help="remove a deck")
    p.add_argument("slug")
    p.set_defaults(func=cmd_remove)

    p = sub.add_parser("branch", help="follow another branch")
    p.add_argument("slug")
    p.add_argument("branch")
    p.set_defaults(func=cmd_branch)

    p = sub.add_parser("rename", help="move a deck to a new slug, redirect the old one")
    p.add_argument("old")
    p.add_argument("new")
    p.set_defaults(func=cmd_rename)

    p = sub.add_parser("source", help="set (or with - remove) a deck's source document")
    p.add_argument("slug")
    p.add_argument("path")
    p.set_defaults(func=cmd_source)

    p = sub.add_parser("import", help="one-off: move root submodules to _src/")
    p.add_argument("--from-tree", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--worksheet", default=DEFAULT_WORKSHEET)
    p.set_defaults(func=cmd_import)

    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except HubError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
