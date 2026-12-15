// slides-hub: Quarto project post-render script.
//
// After a full project render, writes `<output-dir>/_hub/`:
//   manifest.json   what was rendered, from which inputs, with which formats,
//                   and the main document's listing metadata
//   source/         the project as rendered: git-tracked files plus the
//                   rendered documents' _freeze/ folders and _freeze/site_libs/,
//                   minus the always-excluded files and `slides-hub: exclude:`
//
// Runs under Quarto's Deno. No third-party dependencies.
//
//   project:
//     post-render: _extensions/mitchelloharawild/slides-hub/bundle.ts

export const GENERATOR_VERSION = "0.1.0";

export const METADATA_KEYS = [
  "pagetitle",
  "title",
  "subtitle",
  "author",
  "date",
  "description",
  "abstract",
  "categories",
  "keywords",
  "image",
  "citation",
  "other-links",
  "slides-hub",
];

// Directory names excluded wherever they appear in a path (any letter case).
const EXCLUDED_DIR_SEGMENTS = [
  "_dev",
  "_site",
  ".quarto",
  "*_cache",
  "renv",
  ".git",
  "_hub",
  ".ssh",
  ".gnupg",
  ".aws",
];

// File (or directory) names excluded wherever they appear in a path (any
// letter case).
const EXCLUDED_NAME_SEGMENTS = [
  ".Rprofile",
  ".Renviron",
  ".httr-oauth",
  "*.Rproj",
  ".Rhistory",
  ".RData",
  ".env",
  ".env.*",
  "*.pem",
  "*.key",
  ".netrc",
  ".npmrc",
  ".pypirc",
  ".Renviron.*",
  "id_rsa*",
  "id_ed25519*",
  "id_ecdsa*",
  "*.p12",
  "*.pfx",
  ".git-credentials",
  "credentials.json",
  "token*.json",
  "*.secret",
];

// ---------------------------------------------------------------------------
// Pure helpers (exported for tests)

/** Converts a glob (`*`, `**`, `?`) to an anchored regular expression. */
export function globToRegExp(glob: string, ignoreCase = false): RegExp {
  let re = "";
  let i = 0;
  while (i < glob.length) {
    const c = glob[i];
    if (c === "*") {
      if (glob[i + 1] === "*") {
        // `**/` matches zero or more directories; `**` alone matches anything
        if (glob[i + 2] === "/") {
          re += "(?:.*/)?";
          i += 3;
        } else {
          re += ".*";
          i += 2;
        }
        continue;
      }
      re += "[^/]*";
    } else if (c === "?") {
      re += "[^/]";
    } else if ("\\^$+.()|{}[]".includes(c)) {
      re += "\\" + c;
    } else {
      re += c;
    }
    i++;
  }
  return new RegExp("^" + re + "$", ignoreCase ? "i" : "");
}

function segmentMatches(segment: string, pattern: string): boolean {
  return globToRegExp(pattern, true).test(segment);
}

/** Normalises a relative path: `/` separators, no `./`, no trailing `/`. */
export function normalizeRel(p: string): string {
  const parts: string[] = [];
  for (const s of p.replaceAll("\\", "/").split("/")) {
    if (s === "" || s === ".") continue;
    if (s === "..") {
      if (parts.length && parts[parts.length - 1] !== "..") parts.pop();
      else parts.push("..");
      continue;
    }
    parts.push(s);
  }
  return parts.join("/");
}

/**
 * Why a project-relative path is left out of the bundle, or null if it is
 * kept. `outputDir` is the project's output dir, relative to the project root.
 */
export function exclusionReason(
  path: string,
  outputDir: string,
  userExcludes: string[],
): string | null {
  const rel = normalizeRel(path);
  const segments = rel.split("/");
  const dirs = segments.slice(0, -1);
  for (const d of dirs) {
    for (const p of EXCLUDED_DIR_SEGMENTS) {
      if (segmentMatches(d, p)) return `${p}/`;
    }
  }
  for (const s of segments) {
    for (const p of EXCLUDED_NAME_SEGMENTS) {
      if (segmentMatches(s, p)) return p;
    }
  }
  const out = normalizeRel(outputDir);
  if (out && (rel === out || rel.startsWith(out + "/"))) return `${out}/`;
  for (const g of userExcludes) {
    const glob = normalizeRel(String(g));
    if (!glob) continue;
    const re = globToRegExp(glob);
    // a glob matching the path, or one of its parent directories
    for (let n = segments.length; n > 0; n--) {
      if (re.test(segments.slice(0, n).join("/"))) {
        return `slides-hub: exclude: ${g}`;
      }
    }
  }
  return null;
}

/** Parses `git ls-files --cached -s -z` output into path and mode. */
export function parseLsFiles(out: string): { path: string; mode: string }[] {
  const entries: { path: string; mode: string }[] = [];
  const seen = new Set<string>();
  for (const rec of out.split("\0")) {
    if (!rec) continue;
    const tab = rec.indexOf("\t");
    if (tab < 0) continue;
    const mode = rec.slice(0, tab).split(" ")[0];
    const path = rec.slice(tab + 1);
    if (seen.has(path)) continue; // merge conflicts list a path per stage
    seen.add(path);
    entries.push({ path, mode });
  }
  return entries;
}

function isPlainObject(x: unknown): x is Record<string, unknown> {
  return typeof x === "object" && x !== null && !Array.isArray(x);
}

/**
 * Merges metadata the way Quarto merges configuration: objects key by key,
 * arrays concatenated without duplicates, anything else replaced by the
 * later value.
 */
export function mergeMetadata(...layers: unknown[]): Record<string, unknown> {
  const merge = (a: unknown, b: unknown): unknown => {
    if (b === undefined) return a;
    if (Array.isArray(a) || Array.isArray(b)) {
      if (a === undefined || a === null) return b;
      if (b === null) return a;
      const combined = [
        ...(Array.isArray(a) ? a : [a]),
        ...(Array.isArray(b) ? b : [b]),
      ];
      const seen = new Set<string>();
      return combined.filter((v) => {
        const k = JSON.stringify(v);
        if (seen.has(k)) return false;
        seen.add(k);
        return true;
      });
    }
    if (isPlainObject(a) && isPlainObject(b)) {
      const out: Record<string, unknown> = { ...a };
      for (const [k, v] of Object.entries(b)) out[k] = merge(a[k], v);
      return out;
    }
    return b;
  };
  let result: unknown = {};
  for (const l of layers) if (isPlainObject(l)) result = merge(result, l);
  return result as Record<string, unknown>;
}

export function pickMetadata(
  meta: Record<string, unknown>,
): Record<string, unknown> {
  const out: Record<string, unknown> = {};
  for (const k of METADATA_KEYS) if (k in meta) out[k] = meta[k];
  return out;
}

export interface FormatInfo {
  name: string; // the format as written by the author, e.g. letterbox-revealjs
  base: string; // its base format, e.g. revealjs
  outputFile: string; // pandoc output-file, relative to the input's folder
}

export interface DocumentEntry {
  output: string | null;
  formats: string[];
}

const HTML_BASES = new Set([
  "html",
  "revealjs",
  "dashboard",
  "html4",
  "html5",
  "slidy",
  "s5",
  "dzslides",
  "slideous",
]);

export function isHtmlFormat(base: string): boolean {
  return HTML_BASES.has(base);
}

export function dirnameRel(p: string): string {
  const i = p.lastIndexOf("/");
  return i < 0 ? "" : p.slice(0, i);
}

function joinRel(dir: string, file: string): string {
  return normalizeRel(dir ? `${dir}/${file}` : file);
}

/**
 * Maps rendered outputs back to their inputs.
 *
 * `outputs`: output paths relative to the output dir.
 * `inputs`: project inputs, relative to the project root.
 * `formatsOf`: the formats Quarto would render an input to (as `quarto
 * inspect <input>` reports them, in order). Called lazily: inputs in the same
 * folder as an unmapped output first, the others only if needed.
 *
 * Returns the documents and the outputs that matched no input.
 */
export async function mapOutputs(
  outputs: string[],
  inputs: string[],
  formatsOf: (input: string) => Promise<FormatInfo[]>,
): Promise<{
  documents: Record<string, DocumentEntry>;
  unmatched: string[];
  bases: Record<string, string[]>;
}> {
  const wanted = new Set(outputs.map(normalizeRel));
  const cache = new Map<string, FormatInfo[]>();
  const owner = new Map<string, { input: string; format: FormatInfo }[]>();
  const inspect = async (input: string) => {
    if (cache.has(input)) return;
    let formats: FormatInfo[] = [];
    try {
      formats = await formatsOf(input);
    } catch (e) {
      warn(`could not inspect ${input}: ${(e as Error).message}`);
    }
    cache.set(input, formats);
    for (const f of formats) {
      const out = joinRel(dirnameRel(input), f.outputFile);
      if (!owner.has(out)) owner.set(out, []);
      owner.get(out)!.push({ input, format: f });
    }
  };
  const unmapped = () => [...wanted].filter((o) => !owner.has(o));
  // first pass: inputs in the folder of an output
  const dirs = new Set([...wanted].map(dirnameRel));
  for (const input of inputs) {
    if (!unmapped().length) break;
    if (dirs.has(dirnameRel(input))) await inspect(input);
  }
  // second pass: everything else (custom output-file paths)
  for (const input of inputs) {
    if (!unmapped().length) break;
    await inspect(input);
  }

  // documents, with formats in the input's own order
  const rendered = new Map<string, Set<string>>(); // input -> format names
  for (const o of wanted) {
    for (const { input, format } of owner.get(o) ?? []) {
      if (!rendered.has(input)) rendered.set(input, new Set());
      rendered.get(input)!.add(format.name);
    }
  }
  const documents: Record<string, DocumentEntry> = {};
  const bases: Record<string, string[]> = {};
  for (const input of [...rendered.keys()].sort()) {
    const names = rendered.get(input)!;
    const formats = (cache.get(input) ?? []).filter((f) => names.has(f.name));
    const html = formats.find((f) => isHtmlFormat(f.base));
    const first = html ?? formats[0];
    documents[input] = {
      output: first ? joinRel(dirnameRel(input), first.outputFile) : null,
      formats: formats.map((f) => f.name),
    };
    bases[input] = formats.map((f) => f.base);
  }
  return { documents, unmatched: unmapped().sort(), bases };
}

/** The main document: output `index.html`, else the only revealjs one. */
export function pickMain(
  documents: Record<string, DocumentEntry>,
  bases: Record<string, string[]>,
): string | null {
  for (const [k, d] of Object.entries(documents)) {
    if (d.output === "index.html") return k;
  }
  const reveal = Object.keys(documents).filter((k) =>
    (bases[k] ?? []).includes("revealjs")
  );
  return reveal.length === 1 ? reveal[0] : null;
}

/** Local time with its UTC offset, e.g. 2026-07-09T09:12:44+02:00. */
export function isoLocal(d: Date): string {
  const pad = (n: number) => String(Math.trunc(Math.abs(n))).padStart(2, "0");
  const off = -d.getTimezoneOffset();
  const sign = off >= 0 ? "+" : "-";
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}` +
    `T${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}` +
    `${sign}${pad(off / 60)}:${pad(off % 60)}`;
}

/**
 * Relative references in an HTML output: src, href, data-src and
 * data-background-* attribute values that are relative paths.
 */
export function relativeRefs(html: string): string[] {
  const refs = new Set<string>();
  const re =
    /\s(?:src|href|data-src|data-background-[a-z-]+)\s*=\s*("([^"]*)"|'([^']*)')/gi;
  for (const m of html.matchAll(re)) {
    let v = (m[2] ?? m[3] ?? "").trim();
    if (!v || v.startsWith("#") || v.startsWith("/")) continue;
    if (/^[a-z][a-z0-9+.-]*:/i.test(v)) continue; // http:, data:, mailto: …
    v = v.split("#")[0].split("?")[0];
    if (!v) continue;
    try {
      v = decodeURIComponent(v);
    } catch {
      // keep as written
    }
    refs.add(v);
  }
  return [...refs];
}

/** `_freeze/` folders to bundle: one per document, plus site_libs. */
export function freezeDirs(documents: string[]): string[] {
  const dirs = new Set<string>(["_freeze/site_libs"]);
  for (const d of documents) {
    dirs.add(`_freeze/${normalizeRel(d).replace(/\.[^./]+$/, "")}`);
  }
  return [...dirs].sort();
}

/**
 * Why a project-relative path can't be bundled safely, or null: a symlink
 * in any of its components, or a real path outside the project root.
 * `realRoot` is the project root's realpath.
 */
export function unsafePathReason(
  root: string,
  realRoot: string,
  path: string,
  lstatCache = new Map<string, boolean>(),
): string | null {
  const segments = normalizeRel(path).split("/");
  for (let n = 1; n <= segments.length; n++) {
    const prefix = segments.slice(0, n).join("/");
    let isLink = lstatCache.get(prefix);
    if (isLink === undefined) {
      try {
        isLink = Deno.lstatSync(`${root}/${prefix}`).isSymlink;
      } catch {
        isLink = false; // missing: the caller finds out
      }
      lstatCache.set(prefix, isLink);
    }
    if (isLink) return `${prefix} is a symlink`;
  }
  let real: string;
  try {
    real = Deno.realPathSync(`${root}/${path}`);
  } catch {
    return null; // missing: the caller finds out
  }
  const base = realRoot.replace(/\/+$/, "");
  if (real !== base && !real.startsWith(base + "/")) {
    return `its real path is outside the project`;
  }
  return null;
}

// ---------------------------------------------------------------------------
// Side effects

function warn(msg: string) {
  console.error(`WARNING (slides-hub bundle): ${msg}`);
}

function info(msg: string) {
  console.log(`slides-hub bundle: ${msg}`);
}

async function run(
  cmd: string,
  args: string[],
  cwd: string,
): Promise<{ ok: boolean; stdout: string; stderr: string }> {
  try {
    const out = await new Deno.Command(cmd, {
      args,
      cwd,
      stdout: "piped",
      stderr: "piped",
    }).output();
    return {
      ok: out.success,
      stdout: new TextDecoder().decode(out.stdout),
      stderr: new TextDecoder().decode(out.stderr),
    };
  } catch (e) {
    return { ok: false, stdout: "", stderr: (e as Error).message };
  }
}

function quartoBin(): string {
  const bin = Deno.env.get("QUARTO_BIN_PATH");
  if (bin) {
    for (const name of ["quarto", "quarto.cmd", "quarto.exe"]) {
      try {
        Deno.statSync(`${bin}/${name}`);
        return `${bin}/${name}`;
      } catch {
        // next
      }
    }
  }
  return "quarto";
}

async function inspect(
  projDir: string,
  target?: string,
): Promise<Record<string, unknown>> {
  const args = target ? ["inspect", target] : ["inspect"];
  const r = await run(quartoBin(), args, projDir);
  if (!r.ok) throw new Error(r.stderr.trim() || "quarto inspect failed");
  return JSON.parse(r.stdout);
}

function relTo(base: string, p: string): string {
  const b = base.replace(/\/+$/, "");
  if (p === b) return "";
  if (p.startsWith(b + "/")) return p.slice(b.length + 1);
  return p;
}

function walk(root: string, rel = ""): { files: string[]; links: string[] } {
  const files: string[] = [];
  const links: string[] = [];
  let entries: Deno.DirEntry[];
  try {
    entries = [...Deno.readDirSync(rel ? `${root}/${rel}` : root)];
  } catch {
    return { files, links };
  }
  for (const e of entries) {
    const p = rel ? `${rel}/${e.name}` : e.name;
    if (e.isSymlink) links.push(p);
    else if (e.isDirectory) {
      const sub = walk(root, p);
      files.push(...sub.files);
      links.push(...sub.links);
    } else if (e.isFile) files.push(p);
  }
  return { files, links };
}

async function main() {
  const projDir = Deno.cwd();

  if (!Deno.env.get("QUARTO_PROJECT_RENDER_ALL")) {
    info("not a full project render (a single file or a preview): _hub/ not written.");
    return;
  }

  let outputsRaw = Deno.env.get("QUARTO_PROJECT_OUTPUT_FILES");
  const outFile = Deno.env.get("QUARTO_USE_FILE_FOR_PROJECT_OUTPUT_FILES");
  if (outputsRaw === undefined && outFile) {
    outputsRaw = Deno.readTextFileSync(outFile);
  }
  if (!outputsRaw) {
    info("no rendered output files listed by Quarto: _hub/ not written.");
    return;
  }

  // the project: config, inputs, output dir
  const project = await inspect(projDir);
  const config = (project.config ?? {}) as Record<string, unknown>;
  const quartoVersion =
    ((project.quarto ?? {}) as Record<string, unknown>).version ?? null;
  const projCfg = (config.project ?? {}) as Record<string, unknown>;
  const outAbs = Deno.env.get("QUARTO_PROJECT_OUTPUT_DIR") ||
    `${projDir}/${projCfg["output-dir"] ?? "_site"}`;
  const outputDirAbs = outAbs.startsWith("/") ? outAbs : `${projDir}/${outAbs}`;
  const outputDir = normalizeRel(relTo(projDir, outputDirAbs));
  if (!outputDir || outputDir.startsWith("..")) {
    warn(`the output dir (${outAbs}) is not a folder inside the project: _hub/ not written.`);
    return;
  }
  const inputs = (((project.files ?? {}) as Record<string, unknown>).input ??
    []) as string[];
  const inputsRel = inputs.map((p) => normalizeRel(relTo(projDir, p)));

  // git: must be a repository (untracked files are never bundled)
  const top = await run("git", ["rev-parse", "--show-toplevel"], projDir);
  if (!top.ok) {
    warn("not a git repository: only tracked files are bundled, so _hub/ is not written.");
    return;
  }
  const prefix = await run("git", ["rev-parse", "--show-prefix"], projDir);
  const gitPrefix = prefix.stdout.trim().replace(/\/$/, "");
  const head = await run("git", ["rev-parse", "--verify", "-q", "HEAD"], projDir);
  const commit = head.ok && /^[0-9a-f]{40}$/.test(head.stdout.trim())
    ? head.stdout.trim()
    : null;

  // documents
  const outputs = outputsRaw.split("\n").map((s) => s.trim()).filter(Boolean)
    .map((p) => normalizeRel(relTo(projDir, p.startsWith("/") ? p : `${projDir}/${p}`)))
    .map((p) => normalizeRel(relTo(outputDir, p)));
  const { documents, unmatched, bases } = await mapOutputs(
    outputs,
    inputsRel,
    async (input) => {
      const r = await inspect(projDir, input);
      const formats = (r.formats ?? {}) as Record<string, Record<string, unknown>>;
      return Object.entries(formats).map(([name, f]) => {
        const id = (f.identifier ?? {}) as Record<string, unknown>;
        const pandoc = (f.pandoc ?? {}) as Record<string, unknown>;
        return {
          name,
          base: String(id["base-format"] ?? name),
          outputFile: String(pandoc["output-file"] ?? ""),
        };
      });
    },
  );
  for (const o of unmatched) warn(`could not map rendered output ${o} to an input`);
  if (!Object.keys(documents).length) {
    warn("no rendered output could be mapped to an input: _hub/ not written.");
    return;
  }
  const mainDoc = pickMain(documents, bases);
  if (!mainDoc) {
    warn("no main document (no output index.html, and not exactly one revealjs document): manifest main is null.");
  }

  // metadata: the main document's front matter over the project's
  let metadata: Record<string, unknown> = {};
  if (mainDoc) {
    const r = await inspect(projDir, mainDoc);
    const fi = (r.fileInformation ?? {}) as Record<string, Record<string, unknown>>;
    const front = (fi[mainDoc] ?? Object.values(fi)[0] ?? {}).metadata ?? {};
    metadata = pickMetadata(mergeMetadata(config, config.metadata, front));
  }

  // files
  const hubCfg = mergeMetadata(
    config["slides-hub"] as Record<string, unknown>,
    (config.metadata as Record<string, unknown> | undefined)?.["slides-hub"],
  );
  let userExcludes: string[] = [];
  if (hubCfg.exclude !== undefined) {
    if (Array.isArray(hubCfg.exclude)) userExcludes = hubCfg.exclude.map(String);
    else if (typeof hubCfg.exclude === "string") userExcludes = [hubCfg.exclude];
    else warn("slides-hub: exclude: should be a list of globs; ignored.");
  }

  const ls = await run("git", ["ls-files", "--cached", "-s", "-z", "--full-name", "--", "."], projDir);
  if (!ls.ok) {
    warn(`git ls-files failed: ${ls.stderr.trim()}: _hub/ not written.`);
    return;
  }
  const realRoot = Deno.realPathSync(projDir);
  const lstatCache = new Map<string, boolean>();
  const selected = new Set<string>();
  const excluded = new Map<string, string>();
  for (const { path: full, mode } of parseLsFiles(ls.stdout)) {
    const path = gitPrefix ? relTo(gitPrefix, full) : full;
    if (path === full && gitPrefix) continue; // outside the project
    if (mode === "160000") {
      warn(`${path} is a git submodule: not bundled.`);
      continue;
    }
    if (mode === "120000") {
      // a symlink in git, whatever the working copy holds
      warn(`${path} is a symlink in git: not bundled.`);
      continue;
    }
    const why = exclusionReason(path, outputDir, userExcludes);
    if (why) {
      excluded.set(path, why);
      continue;
    }
    const unsafe = unsafePathReason(projDir, realRoot, path, lstatCache);
    if (unsafe) {
      warn(`${path}: ${unsafe}: not bundled.`);
      continue;
    }
    let st: Deno.FileInfo;
    try {
      st = Deno.lstatSync(`${projDir}/${path}`);
    } catch {
      continue; // tracked but deleted from the working copy
    }
    if (st.isFile) selected.add(path);
  }

  // _freeze/: only the rendered documents' folders and site_libs/
  let freezeOk = false;
  try {
    const st = Deno.lstatSync(`${projDir}/_freeze`);
    if (st.isSymlink) warn("_freeze is a symlink: no frozen results bundled.");
    else freezeOk = st.isDirectory;
  } catch {
    // no _freeze/
  }
  if (freezeOk) {
    for (const input of Object.keys(documents)) {
      const why = exclusionReason(input, outputDir, userExcludes);
      if (why) {
        warn(`${input} was rendered but is excluded from the bundle (${why}): the hub will serve the deck as published.`);
      }
    }
    for (const dir of freezeDirs(Object.keys(documents))) {
      // an excluded document's freeze goes with it
      const doc = Object.keys(documents).find((d) =>
        `_freeze/${normalizeRel(d).replace(/\.[^./]+$/, "")}` === dir
      );
      if (doc && exclusionReason(doc, outputDir, userExcludes)) continue;
      const unsafeDir = unsafePathReason(projDir, realRoot, dir, lstatCache);
      if (unsafeDir) {
        warn(`${dir}: ${unsafeDir}: not bundled.`);
        continue;
      }
      const freeze = walk(projDir, dir);
      for (const l of freeze.links) warn(`${l} is a symlink: not bundled.`);
      for (const path of freeze.files) {
        const why = exclusionReason(path, outputDir, userExcludes);
        if (why) {
          excluded.set(path, why);
          continue;
        }
        const unsafe = unsafePathReason(projDir, realRoot, path, lstatCache);
        if (unsafe) {
          warn(`${path}: ${unsafe}: not bundled.`);
          continue;
        }
        selected.add(path);
      }
    }
  }

  // warn about outputs referring to files the hub's render won't have
  const docStems = Object.keys(documents).map((k) => k.replace(/\.[^./]+$/, "") + "_files/");
  for (const o of outputs) {
    if (!/\.html?$/i.test(o)) continue;
    let html: string;
    try {
      html = Deno.readTextFileSync(`${outputDirAbs}/${o}`);
    } catch {
      continue;
    }
    for (const ref of relativeRefs(html)) {
      const p = normalizeRel(joinRel(dirnameRel(o), ref));
      if (!p || p.startsWith("..") || selected.has(p)) continue;
      if (p.startsWith("site_libs/") || docStems.some((s) => p.startsWith(s))) continue;
      let exists = false;
      try {
        exists = Deno.statSync(`${projDir}/${p}`).isFile;
      } catch {
        exists = false;
      }
      if (!exists) continue;
      if (excluded.has(p)) {
        warn(`${o} refers to ${p}, which is excluded from the bundle (${excluded.get(p)}).`);
      } else {
        warn(`${o} refers to ${p}, which git doesn't track: the hub's render won't have it.`);
      }
    }
  }

  // write _hub/
  const hubDir = `${outputDirAbs}/_hub`;
  try {
    Deno.removeSync(hubDir, { recursive: true });
  } catch {
    // not there
  }
  Deno.mkdirSync(`${hubDir}/source`, { recursive: true });
  const sorted = [...selected].sort();
  for (const path of sorted) {
    const dest = `${hubDir}/source/${path}`;
    Deno.mkdirSync(dest.slice(0, dest.lastIndexOf("/")), { recursive: true });
    Deno.copyFileSync(`${projDir}/${path}`, dest);
  }

  const manifest = {
    schema: 1,
    kind: "bundle",
    generator: `slides-hub ${GENERATOR_VERSION}`,
    quarto: quartoVersion,
    rendered: isoLocal(new Date()),
    commit,
    documents,
    main: mainDoc,
    metadata,
  };
  Deno.writeTextFileSync(
    `${hubDir}/manifest.json`,
    JSON.stringify(manifest, null, 2) + "\n",
  );
  info(`wrote ${outputDir}/_hub/ (${sorted.length} source files; main: ${mainDoc ?? "none"}).`);
}

if (import.meta.main) {
  await main();
}
