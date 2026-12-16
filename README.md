# slides-hub

The `slides-hub` Quarto extension (the `extension` branch of `mitchelloharawild/slides`) for decks published to a slides hub: the
hub of `mitchelloharawild/slides`, <https://slides.mitchelloharawild.com/>, or
any hub built the same way. The deck names its hub with `hub: repo:`.

The hub re-renders each deck from its sources and frozen results, with the
current Quarto, so that all decks share one `site_libs/` and one copy of each
background. The `slides-hub` extension makes a talk repo's normal publish
carry what the hub needs. It doesn't change how a deck looks.

## What it does

| Part | Does |
|---|---|
| `bundle.ts` (post-render script) | After a **full** project render, writes `_site/_hub/`: `manifest.json` (the documents rendered, their formats, the main document and its listing metadata) and `source/` (the project as rendered: every file git tracks, plus `_freeze/`). Partial renders and previews are skipped |
| `slides-hub` filter | Registers the files that reveal.js background attributes point at (`background-iframe`, `background-video`, `background-image`, and their `data-` forms) with `quarto.doc.add_resource()`, so they are copied into the output without `project.resources`. Warns if the deck has no `pagetitle`, `date`, `hub.repo` or `hub.slug`, if `citation.type` isn't `speech`, for unknown `hub` keys and for an invalid slug |
| Canonical link (filter) | Writes `<link rel="canonical" href="<hub address><slug>/">` in the deck from `hub.slug`. The hub address is `hub.url`, or else `https://<owner>.github.io/<name>/` from `hub.repo`. No valid slug or no address, no link |
| `publish.ts` | `quarto publish gh-pages --no-prompt --no-browser` (so it does not wait for the talk repo's own Pages site), then starts the `sync.yml` workflow of the hub named by `hub.repo` with your own `gh` login. Without `gh`, not signed in or no `hub.repo`, the hub picks the deck up on its next scheduled run |

### What goes into `_hub/source/`

The working copy of every file **git tracks** (`git ls-files --cached`),
plus, from `_freeze/`, the folder of each document rendered in this run
(`_freeze/<document path without extension>/`) and `_freeze/site_libs/`.
Frozen results of deleted, unrendered or excluded documents are left out. **Untracked files are never included**, even
if git doesn't ignore them: commit what the deck needs. Left out even when
tracked, wherever they appear in the tree, in any letter case:

- `_dev/`, `_site/` (and the project's `output-dir`), `.quarto/`, `*_cache/`,
  `renv/`, `.git/`, `_hub/`
- `.Rprofile`, `.Renviron`, `.Renviron.*`, `.httr-oauth`, `*.Rproj`,
  `.Rhistory`, `.RData`, `.env`, `.env.*`, `*.pem`, `*.key`, `*.p12`, `*.pfx`,
  `id_rsa*`, `id_ed25519*`, `id_ecdsa*`, `.netrc`, `.npmrc`, `.pypirc`,
  `.git-credentials`, `credentials.json`, `token*.json`, `*.secret`, and the
  folders `.ssh/`, `.gnupg/`, `.aws/`
- symlinks (a symlink in any part of the path, a symlinked `_freeze`, an
  entry git records as a symlink, or anything whose real path is outside the
  project) and git submodules, with a warning
- anything matching `hub: exclude:` in `_quarto.yml` (globs relative
  to the project root, with `*`, `**` and `?`; a folder excludes its
  contents), for example large data files only code reads; an excluded
  document's frozen results go with it

The script warns when a rendered page refers to a file that isn't bundled
(untracked or excluded), since the hub's render won't have it.

The bundle is published on the talk repo's `gh-pages` branch: a talk repo
that is ever made private must not use it.

## Unsplash credits

Credits for Unsplash photos are a separate extension,
[`mitchelloharawild/quarto-unsplash-credits`](https://github.com/mitchelloharawild/quarto-unsplash-credits)
(`quarto add mitchelloharawild/quarto-unsplash-credits`). It caches photo metadata in
the project's committed `unsplash.yml`; the hub only reads that file and never
fetches.

## Adding it to a talk

```sh
quarto add mitchelloharawild/slides@extension
```

The extension lives on the `extension` branch of the hub's repository; its
`main` branch is the hub itself. It installs into
`_extensions/mitchelloharawild/slides-hub/`.

```yaml
# _quarto.yml
project:
  type: website
  post-render: _extensions/mitchelloharawild/slides-hub/bundle.ts
execute:
  freeze: auto
filters:
  - slides-hub
```

`execute: freeze: auto` replaces a project-wide `execute: cache: true`: the
hub renders from `_freeze/` and never runs the deck's code. Remove
`project.resources`: files the deck links to are found by Quarto, and
background files by the filter.

In the deck's front matter, the standard Quarto metadata and the hub's key:

```yaml
---
format: letterbox-revealjs
pagetitle: "Semantic vectors for safer statistics"
author: Mitchell O'Hara-Wild
date: 2026-07-09
image: preview.png
citation:
  type: speech
  genre: Contributed talk
  event-title: "useR! 2026"
  event-place: Warsaw, Poland
hub:
  repo: mitchelloharawild/slides   # the hub's repository (owner/name)
  slug: user2026          # the deck's folder on the hub
  # url: https://slides.example.org/   # the hub's address, if not <owner>.github.io/<name>/
  # listed: false         # served, but not listed
---
```

`hub:` keys: `repo` (the hub's GitHub repository, `owner/name`), `url` (the
hub's address, for the canonical link), `slug` (`^[A-Za-z0-9][A-Za-z0-9-]*$`),
`listed` (default `true`), `video` (the recording's URL), `entry` (decks
without a bundle only) and `exclude` (`_quarto.yml` only). The hub reads the
keys it uses; `repo` and `url` are for this extension. A hub whose workflow
isn't `sync.yml` taking `repo` and `rebuild` inputs isn't started by
`publish.ts`, and picks decks up on its own schedule.

## Publishing

Commit first (untracked files aren't bundled), then:

```sh
quarto run _extensions/mitchelloharawild/slides-hub/publish.ts
```

`--no-browser` stops `quarto publish` from waiting up to 5 minutes for the talk
repo's own GitHub Pages site (the decks are served by the hub; the talk
repos' Pages can be off). Extra arguments are passed to `quarto publish gh-pages`. If the publish
fails, the script exits with its status and doesn't tell the hub. A plain
`quarto publish gh-pages` works too; the hub then notices on its next scheduled run.

## The manifest

```json
{
  "schema": 1,
  "kind": "bundle",
  "generator": "slides-hub 0.1.0",
  "quarto": "1.10.18",
  "rendered": "2026-07-09T09:12:44+02:00",
  "commit": "<HEAD sha, or null>",
  "documents": {
    "index.qmd": {"output": "index.html", "formats": ["letterbox-revealjs"]}
  },
  "main": "index.qmd",
  "metadata": {"pagetitle": "…", "date": "2026-07-09", "hub": {"repo": "mitchelloharawild/slides", "slug": "user2026"}}
}
```

`documents` lists every input Quarto rendered in the run (from
`QUARTO_PROJECT_OUTPUT_FILES`), each with the formats it was rendered to, as
the author named them. The outputs are mapped back to inputs with
`quarto inspect`: the project's inputs, and each candidate input's formats
and `output-file`. `metadata` is the main document's front matter merged over
`_quarto.yml` (top level and `metadata:`), keeping only the listing fields.

## Development

```sh
/opt/quarto/bin/tools/x86_64/deno test -A --no-lock tests/
```

The end-to-end tests (`tests/bundle_e2e_test.ts`) build temporary git repos
and need `git` and `quarto` on PATH.
