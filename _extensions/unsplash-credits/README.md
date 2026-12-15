# unsplash-credits

A Quarto Lua filter that fills a credits placeholder with the photographers of
the Unsplash photos used in a deck. It reads credits from a committed
`unsplash.yml`; it never uses the network and never fails a render.

## Use

1. Add the filter: `filters: [unsplash-credits]` (after `quarto add`).
2. Where the credits go, place an empty div:

   ```markdown
   ::: {.unsplash-credits}
   :::
   ```
3. Add credits to `unsplash.yml` (below) with `unsplash-fetch.ts`.

Photos are found in the document: every image source and every
`background-image` / `data-background-image` attribute whose base name is
`<name>-<id>-unsplash.<jpg|jpeg|webp>`. The id is the 11 characters before
`-unsplash` (it may contain `-` or `_`; `amjd-rdwan--MDJDYKQz6E-unsplash.jpg`
has name `amjd-rdwan` and id `-MDJDYKQz6E`). A `/shared/<hash12>-` prefix on the
file name is ignored, so the hub's rewritten paths work. Each photo is listed
once, in order of appearance.

Output, as the old R chunk: `Name: [description](https://unsplash.com/photos/<id>)`,
where the description is cut to `max(1, 60 - length(name))` characters and
followed by `…` if cut; no description gives `Photo`. A photo missing from the
file is credited with the name from its file name (`Amjd Rdwan`) and its link,
with a warning. If the file is missing, all photos get this fallback.

## unsplash.yml

Keyed by photo id; one level of fields. Values may be plain, `'single'` or
`"double"` quoted (this is a small YAML subset; flow style `{...}` is not read).

```yaml
"-MDJDYKQz6E":
  name: "amjd rdwan"
  profile: "https://unsplash.com/@amjd"   # recorded, not shown
  description: "beautiful colors"          # Unsplash's description, may be empty
```

It is looked up in the project root (then the document's folder). To use
another file, set it in the metadata (path relative to the project root):

```yaml
unsplash-credits:
  file: shared/unsplash.yml
```

## Fetching credits

```sh
UNSPLASH_ACCESS=<access key> quarto run _extensions/<owner>/unsplash-credits/unsplash-fetch.ts [dir] [--file path]
```

Scans the `.qmd` files under `dir` (default `.`) for Unsplash photos and
appends those missing from `unsplash.yml` using the Unsplash API (a per-photo
`GET /photos/<id>`). Existing entries and comments are kept. Without
`UNSPLASH_ACCESS` it lists the missing ids and exits with status 1; photos that
fail to fetch are reported and give a non-zero exit. `UNSPLASH_API_BASE`
changes the API address (for testing). Commit the resulting file.

## Tests

`tests/unsplash-credits/run-tests.sh` (needs quarto only; no R, key or network;
uses a local stub server for the fetch script).
