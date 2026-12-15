// deno test tests/   (Quarto's Deno works: quarto run is not needed)
import {
  exclusionReason,
  type FormatInfo,
  freezeDirs,
  globToRegExp,
  isoLocal,
  mapOutputs,
  mergeMetadata,
  normalizeRel,
  parseLsFiles,
  pickMain,
  pickMetadata,
  relativeRefs,
} from "../_extensions/slides-hub/bundle.ts";

function eq(actual: unknown, expected: unknown, msg = "") {
  const a = JSON.stringify(actual);
  const e = JSON.stringify(expected);
  if (a !== e) throw new Error(`${msg}\n  expected ${e}\n  actual   ${a}`);
}

Deno.test("globs", () => {
  eq(globToRegExp("*.csv").test("a.csv"), true);
  eq(globToRegExp("*.csv").test("data/a.csv"), false);
  eq(globToRegExp("data/**").test("data/x/y.csv"), true);
  eq(globToRegExp("**/*.csv").test("a.csv"), true);
  eq(globToRegExp("**/*.csv").test("a/b/c.csv"), true);
  eq(globToRegExp("file?.txt").test("file1.txt"), true);
  eq(globToRegExp("a.b").test("axb"), false);
});

Deno.test("always-excluded files, on any path segment", () => {
  const ex = (p: string) => exclusionReason(p, "_site", []);
  for (
    const p of [
      ".Rprofile",
      "sub/.Rprofile",
      ".Renviron",
      ".httr-oauth",
      "talk.Rproj",
      ".Rhistory",
      ".RData",
      ".env",
      ".env.local",
      "certs/server.pem",
      "id.key",
      ".netrc",
      ".npmrc",
      ".pypirc",
      "_dev/notes.md",
      "_site/index.html",
      "promo/_site/x.html",
      ".quarto/x",
      "index_cache/html/x.rdb",
      "renv/activate.R",
      ".git/config",
      "_hub/manifest.json",
    ]
  ) {
    if (ex(p) === null) throw new Error(`${p} should be excluded`);
  }
  for (
    const p of [
      "index.qmd",
      "renv.lock",
      "_freeze/index/execute-results/html.json",
      "backgrounds/vector-particles.html",
      ".gitignore",
      "keys/notes.md",
      "my_cache.txt",
      "media/environment.svg",
    ]
  ) {
    eq(ex(p), null, `${p} should be kept`);
  }
});

Deno.test("output dir other than _site, anchored at the root", () => {
  eq(exclusionReason("docs/index.html", "docs", []), "docs/");
  eq(exclusionReason("talk/docs/index.html", "docs", []), null);
});

Deno.test("slides-hub: exclude globs, anchored at the project root", () => {
  const ex = (p: string) =>
    exclusionReason(p, "_site", ["data/big.csv", "raw", "**/*.parquet"]);
  eq(ex("data/big.csv") !== null, true);
  eq(ex("data/small.csv"), null);
  eq(ex("raw/a/b.txt") !== null, true, "a folder excludes its contents");
  eq(ex("x/raw/b.txt"), null);
  eq(ex("a/b/c.parquet") !== null, true);
});

Deno.test("git ls-files -s -z parsing: modes, conflict stages", () => {
  const out = "100644 aaa 0\tindex.qmd\0" +
    "160000 bbb 0\tvendor/sub\0" +
    "100644 ccc 1\tconflict.txt\x00100644 ddd 2\tconflict.txt\0" +
    "120000 eee 0\tlink with space\0";
  eq(parseLsFiles(out), [
    { path: "index.qmd", mode: "100644" },
    { path: "vendor/sub", mode: "160000" },
    { path: "conflict.txt", mode: "100644" },
    { path: "link with space", mode: "120000" },
  ]);
});

Deno.test("normalizeRel", () => {
  eq(normalizeRel("./a//b/"), "a/b");
  eq(normalizeRel("a/../b"), "b");
  eq(normalizeRel("a\\b"), "a/b");
});

const FORMATS: Record<string, FormatInfo[]> = {
  "index.qmd": [
    { name: "letterbox-revealjs", base: "revealjs", outputFile: "index.html" },
  ],
  "demo/extra.qmd": [
    { name: "html", base: "html", outputFile: "extra.html" },
    { name: "revealjs", base: "revealjs", outputFile: "extra-slides.html" },
    { name: "pdf", base: "pdf", outputFile: "extra.pdf" },
  ],
  "promo/linkedin.md": [
    { name: "revealjs", base: "revealjs", outputFile: "linkedin.html" },
  ],
  "other.qmd": [{ name: "html", base: "html", outputFile: "sub/custom.html" }],
};

Deno.test("outputs mapped back to inputs and formats", async () => {
  const inspected: string[] = [];
  const r = await mapOutputs(
    [
      "index.html",
      "demo/extra-slides.html",
      "demo/extra.html",
      "sub/custom.html",
      "nothing/here.html",
    ],
    Object.keys(FORMATS),
    (i) => {
      inspected.push(i);
      return Promise.resolve(FORMATS[i]);
    },
  );
  eq(r.documents, {
    "demo/extra.qmd": {
      output: "demo/extra.html",
      formats: ["html", "revealjs"], // input order; pdf not rendered this run
    },
    "index.qmd": { output: "index.html", formats: ["letterbox-revealjs"] },
    "other.qmd": { output: "sub/custom.html", formats: ["html"] },
  });
  eq(r.unmatched, ["nothing/here.html"]);
  eq(pickMain(r.documents, r.bases), "index.qmd");
});

Deno.test("inputs in other folders are inspected only when needed", async () => {
  const inspected: string[] = [];
  await mapOutputs(["index.html"], Object.keys(FORMATS), (i) => {
    inspected.push(i);
    return Promise.resolve(FORMATS[i]);
  });
  eq(inspected, ["index.qmd"]);
});

Deno.test("main: the only revealjs document, else null", async () => {
  const one = await mapOutputs(
    ["promo/linkedin.html"],
    ["promo/linkedin.md"],
    (i) => Promise.resolve(FORMATS[i]),
  );
  eq(pickMain(one.documents, one.bases), "promo/linkedin.md");
  const two = await mapOutputs(
    ["promo/linkedin.html", "demo/extra-slides.html"],
    ["promo/linkedin.md", "demo/extra.qmd"],
    (i) => Promise.resolve(FORMATS[i]),
  );
  eq(pickMain(two.documents, two.bases), null);
});

Deno.test("a document whose first format isn't HTML: output is the HTML one", async () => {
  const r = await mapOutputs(
    ["report.pdf", "report.html"],
    ["report.qmd"],
    () =>
      Promise.resolve([
        { name: "pdf", base: "pdf", outputFile: "report.pdf" },
        { name: "html", base: "html", outputFile: "report.html" },
      ]),
  );
  eq(r.documents, {
    "report.qmd": { output: "report.html", formats: ["pdf", "html"] },
  });
});

Deno.test("metadata: front matter over the project, as Quarto merges", () => {
  const project = {
    project: { type: "website" },
    author: "Project Author",
    categories: ["r"],
    "slides-hub": { exclude: ["big.csv"] },
    metadata: { citation: { type: "speech", genre: "Talk" } },
  };
  const front = {
    pagetitle: "Deck",
    date: "2026-07-09",
    categories: ["vctrs"],
    citation: { "event-title": "useR!" },
    "slides-hub": { slug: "user2026" },
    format: { revealjs: {} },
  };
  const m = pickMetadata(mergeMetadata(project, project.metadata, front));
  eq(m, {
    pagetitle: "Deck",
    author: "Project Author",
    date: "2026-07-09",
    categories: ["r", "vctrs"],
    citation: { type: "speech", genre: "Talk", "event-title": "useR!" },
    "slides-hub": { exclude: ["big.csv"], slug: "user2026" },
  });
});

Deno.test("relative references in HTML", () => {
  const html = `<img src="media/a.svg"> <a href="https://x.org/">x</a>
    <section data-background-iframe="backgrounds/p.html?x=1#y"></section>
    <video data-src='media/elmo.webm'></video> <a href="#slide">s</a>
    <img src="data:image/png;base64,AAA"> <a href="/abs">a</a>
    <a href="files/my%20file.pdf">f</a>`;
  eq(relativeRefs(html).sort(), [
    "backgrounds/p.html",
    "files/my file.pdf",
    "media/a.svg",
    "media/elmo.webm",
  ]);
});

Deno.test("rendered keeps the local offset", () => {
  eq(/^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d$/.test(isoLocal(new Date())), true);
});

Deno.test("always-excluded: any letter case, credentials and keys", () => {
  for (
    const p of [
      ".ENV",
      "server.KEY",
      ".RPROFILE",
      ".Renviron.site",
      "id_rsa",
      "id_rsa.pub",
      "keys/id_ed25519",
      "id_ecdsa",
      "cert.p12",
      "cert.PFX",
      ".git-credentials",
      "credentials.json",
      "home/.ssh/config",
      ".gnupg/pubring.kbx",
      ".AWS/credentials",
      "token.json",
      "token-drive.json",
      "app.secret",
    ]
  ) {
    if (exclusionReason(p, "_site", []) === null) {
      throw new Error(`${p} should be excluded`);
    }
  }
  eq(exclusionReason("tokens.md", "_site", []), null);
  eq(exclusionReason("media/credentials.svg", "_site", []), null);
});

Deno.test("freeze folders: one per document, plus site_libs", () => {
  eq(freezeDirs(["index.qmd", "demo/extra.qmd", "promo/linkedin.md"]), [
    "_freeze/demo/extra",
    "_freeze/index",
    "_freeze/promo/linkedin",
    "_freeze/site_libs",
  ]);
});
