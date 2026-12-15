#!/usr/bin/env bash
# Tests for the unsplash-credits extension. Needs quarto; no R, key or network.
set -u
here="$(cd "$(dirname "$0")" && pwd)"
ext="$here/../../_extensions/unsplash-credits"
work="$(mktemp -d)"; trap 'kill $stub_pid 2>/dev/null; rm -rf "$work"' EXIT
stub_pid=
fail=0
check() { if eval "$2"; then echo "ok   - $1"; else echo "FAIL - $1"; fail=1; fi; }

new_deck() { rm -rf "$work/deck"; cp -r "$here/fixture" "$work/deck"
  mkdir -p "$work/deck/_extensions"; cp -r "$ext" "$work/deck/_extensions/"; }

# 1. Render without a key or network
new_deck
env -u UNSPLASH_ACCESS -u UNSPLASH_API_BASE quarto render "$work/deck/index.qmd" >"$work/render.log" 2>&1
check "render succeeds without key" "[ -f '$work/deck/index.html' ]"
html="$work/deck/index.html"
check "warning for photo missing from unsplash.yml" "grep -q 'ZZZZZZZZZZZ.*not in unsplash.yml' '$work/render.log'"
check "no warning for listed photos" "! grep -q 'MDJDYKQz6E.*not in' '$work/render.log'"
check "id starting with - (image)" "grep -q '>amjd rdwan: <a href=\"https://unsplash.com/photos/-MDJDYKQz6E\">beautiful colors</a>' '$html'"
check "id with _ (background-image), empty description -> Photo" "grep -q 'Max Saeling: <a href=\"https://unsplash.com/photos/_CGxNOLM1gQ\">Photo</a>' '$html'"
check "/shared/<hash>- path (image)" "grep -q 'photos/OegFhZfw6Ok\">set of tools' '$html'"
check "/shared/<hash>- path (data-background-image with query)" "grep -q 'photos/70l1tDAI6rM\">From the exhibition “The Nineties: A Glossary of Ev…</a>' '$html'"
check "fallback name from file name" "grep -q 'New Person: <a href=\"https://unsplash.com/photos/ZZZZZZZZZZZ\">Photo</a>' '$html'"
check "each photo listed once" "[ \$(grep -o 'unsplash.com/photos/-MDJDYKQz6E' '$html' | wc -l) -eq 1 ]"
check "document order" "[ \"\$(grep -o 'unsplash.com/photos/[-_A-Za-z0-9]*' '$html' | tr '\n' ' ')\" = 'unsplash.com/photos/-MDJDYKQz6E unsplash.com/photos/_CGxNOLM1gQ unsplash.com/photos/OegFhZfw6Ok unsplash.com/photos/70l1tDAI6rM unsplash.com/photos/ZZZZZZZZZZZ ' ]"

# 2. Credits file elsewhere, set in metadata
new_deck; mkdir "$work/deck/meta"; mv "$work/deck/unsplash.yml" "$work/deck/meta/credits.yml"
sed -i 's/^filters:/unsplash-credits:\n  file: meta\/credits.yml\nfilters:/' "$work/deck/index.qmd"
env -u UNSPLASH_ACCESS quarto render "$work/deck/index.qmd" >"$work/render2.log" 2>&1
check "metadata 'file' option" "grep -q 'set of tools' '$work/deck/index.html' && ! grep -q 'MDJDYKQz6E.*not in' '$work/render2.log' && ! grep -q 'no credits file' '$work/render2.log'"

# 3. Missing credits file: still renders, with a warning
new_deck; rm "$work/deck/unsplash.yml"
env -u UNSPLASH_ACCESS quarto render "$work/deck/index.qmd" >"$work/render3.log" 2>&1
check "no unsplash.yml: render succeeds with warning" "[ -f '$work/deck/index.html' ] && grep -q 'no credits file found' '$work/render3.log' && grep -q 'Amjd Rdwan: <a' '$work/deck/index.html'"

# 4. unsplash-fetch.ts against a stub server
new_deck; rm "$work/deck/unsplash.yml"
cat >"$work/stub.ts" <<'TS'
Deno.serve({ port: 0, onListen: ({ port }) => console.log(port) }, (req) => {
  const id = new URL(req.url).pathname.split("/").pop()!;
  if (!(req.headers.get("authorization") ?? "").startsWith("Client-ID stub-key")) return new Response("{}", { status: 401 });
  if (id === "ZZZZZZZZZZZ") return new Response("{}", { status: 404 });
  return Response.json({ id, description: id === "_CGxNOLM1gQ" ? null : `Photo ${id}, with: colons "quotes"`,
    user: { name: `Photographer ${id}`, username: "u" + id, links: { html: `https://unsplash.com/@u${id}` } } });
});
TS
quarto run "$work/stub.ts" >"$work/stub.out" 2>&1 & stub_pid=$!
for _ in $(seq 50); do [ -s "$work/stub.out" ] && break; sleep 0.2; done
port="$(head -1 "$work/stub.out")"
env -u UNSPLASH_ACCESS quarto run "$ext/unsplash-fetch.ts" "$work/deck" >"$work/f1.log" 2>&1; rc=$?
check "fetch without key exits non-zero and lists ids" "[ $rc -ne 0 ] && grep -q 'UNSPLASH_ACCESS is not set' '$work/f1.log' && grep -q -- '-MDJDYKQz6E' '$work/f1.log'"
check "fetch without key writes nothing" "[ ! -e '$work/deck/unsplash.yml' ]"
UNSPLASH_ACCESS=stub-key UNSPLASH_API_BASE="http://localhost:$port" quarto run "$ext/unsplash-fetch.ts" "$work/deck" >"$work/f2.log" 2>&1; rc=$?
check "fetch with key: 4 added, 1 failed (404) -> non-zero" "[ $rc -ne 0 ] && grep -q 'failed ZZZZZZZZZZZ' '$work/f2.log' && [ \$(grep -c '^  name:' '$work/deck/unsplash.yml') -eq 4 ]"
UNSPLASH_ACCESS=stub-key UNSPLASH_API_BASE="http://localhost:$port" quarto run "$ext/unsplash-fetch.ts" "$work/deck" >"$work/f3.log" 2>&1
check "second fetch only retries the missing id" "grep -q '1 missing' '$work/f3.log'"
env -u UNSPLASH_ACCESS quarto render "$work/deck/index.qmd" >"$work/render4.log" 2>&1
check "render uses fetched file" "grep -q 'Photographer -MDJDYKQz6E: <a href=\"https://unsplash.com/photos/-MDJDYKQz6E\">Photo -MDJDYKQz6E, with: colons .quo…</a>' '$work/deck/index.html'"

[ $fail -eq 0 ] && echo "all passed" || { echo "FAILURES"; exit 1; }
