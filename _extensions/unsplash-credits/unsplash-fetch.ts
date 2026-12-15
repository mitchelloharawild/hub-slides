// Adds the credits for Unsplash photos used by a talk to unsplash.yml.
//
//   quarto run _extensions/<owner>/unsplash-credits/unsplash-fetch.ts [dir] [--file path]
//
// Scans the .qmd files under `dir` (default: the current directory) for images
// named `<name>-<id>-unsplash.<jpg|jpeg|webp>`, and for ids missing from
// `unsplash.yml` fetches the photographer and description from the Unsplash
// API. Needs the UNSPLASH_ACCESS environment variable (an Unsplash access key).
// Without it, lists the missing ids and exits with status 1.
//
// UNSPLASH_API_BASE overrides the API address (default https://api.unsplash.com),
// which is only useful for testing against a stub server.

const IMAGE_RE =
  /[^\/"'()\[\]<>=\s]+?-([A-Za-z0-9_-]{11})-unsplash\.(?:jpe?g|webp)(?![A-Za-z0-9])/gi;
const SKIP_DIRS = new Set(["_site", "_freeze", "_hub", "_extensions", "node_modules", ".git", "renv"]);

function parseArgs(args: string[]) {
  let dir = ".";
  let file: string | undefined;
  for (let i = 0; i < args.length; i++) {
    if (args[i] === "--file") file = args[++i];
    else if (args[i].startsWith("--file=")) file = args[i].slice(7);
    else dir = args[i];
  }
  return { dir, file: file ?? `${dir}/unsplash.yml` };
}

function* qmdFiles(dir: string): Generator<string> {
  for (const entry of Deno.readDirSync(dir)) {
    const path = `${dir}/${entry.name}`;
    if (entry.isDirectory) {
      if (!SKIP_DIRS.has(entry.name) && !entry.name.startsWith(".")) yield* qmdFiles(path);
    } else if (entry.isFile && entry.name.endsWith(".qmd")) {
      yield path;
    }
  }
}

function findIds(dir: string): string[] {
  const ids: string[] = [];
  for (const path of qmdFiles(dir)) {
    const text = Deno.readTextFileSync(path);
    for (const m of text.matchAll(IMAGE_RE)) {
      if (!ids.includes(m[1])) ids.push(m[1]);
    }
  }
  return ids;
}

function knownIds(file: string): Set<string> {
  const known = new Set<string>();
  let text = "";
  try {
    text = Deno.readTextFileSync(file);
  } catch (_) {
    return known;
  }
  for (const line of text.split(/\r?\n/)) {
    const m = line.match(/^(?:"([^"]+)"|'([^']+)'|([^\s#:][^:]*)):\s*(?:#.*)?$/);
    if (m) known.add(m[1] ?? m[2] ?? m[3]);
  }
  return known;
}

const q = (s: string) => JSON.stringify(s.replace(/\s+/g, " ").trim()); // valid YAML double-quoted

async function fetchCredit(base: string, key: string, id: string) {
  const res = await fetch(`${base}/photos/${encodeURIComponent(id)}`, {
    headers: { Authorization: `Client-ID ${key}`, "Accept-Version": "v1" },
  });
  if (!res.ok) throw new Error(`HTTP ${res.status} ${res.statusText}`);
  const photo = await res.json();
  const name = photo?.user?.name;
  if (!name) throw new Error("response has no user name");
  const username = photo.user.username;
  const profile = photo.user.links?.html ??
    (username ? `https://unsplash.com/@${username}` : "");
  return { name, profile, description: photo.description ?? "" };
}

const { dir, file } = parseArgs(Deno.args);
const ids = findIds(dir);
const known = knownIds(file);
const missing = ids.filter((id) => !known.has(id));

console.log(`${ids.length} Unsplash photo(s) in ${dir}, ${missing.length} missing from ${file}.`);
if (missing.length === 0) Deno.exit(0);

const key = Deno.env.get("UNSPLASH_ACCESS");
if (!key) {
  console.error(
    `UNSPLASH_ACCESS is not set, so the credits cannot be fetched. Missing ids:\n` +
      missing.map((id) => `  ${id}`).join("\n") +
      `\nSet UNSPLASH_ACCESS to an Unsplash access key and run this script again.`,
  );
  Deno.exit(1);
}

const base = (Deno.env.get("UNSPLASH_API_BASE") ?? "https://api.unsplash.com").replace(/\/+$/, "");
let out = "";
try {
  const existing = Deno.readTextFileSync(file);
  if (existing.length > 0 && !existing.endsWith("\n")) out += "\n";
} catch (_) {
  out += "# Credits for Unsplash photos, keyed by photo id. Added by unsplash-fetch.ts;\n" +
    "# edit by hand if needed. Used by the unsplash-credits filter.\n";
}

let failed = 0;
for (const id of missing) {
  try {
    const c = await fetchCredit(base, key, id);
    out += `${q(id)}:\n  name: ${q(c.name)}\n  profile: ${q(c.profile)}\n  description: ${q(c.description)}\n`;
    console.log(`  added ${id}: ${c.name}`);
  } catch (e) {
    failed++;
    console.error(`  failed ${id}: ${(e as Error).message}`);
  }
}
if (out.trim().length > 0) Deno.writeTextFileSync(file, out, { append: true });
if (failed > 0) {
  console.error(`${failed} photo(s) could not be fetched.`);
  Deno.exit(1);
}
