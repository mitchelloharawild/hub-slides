// End-to-end tests of bundle.ts: a temporary git repo holding a tiny Quarto
// project, the environment Quarto gives a post-render script, and the script
// run as Quarto runs it. Needs `quarto` on PATH (for `quarto inspect`) and
// `git`.
//
//   deno test -A --no-lock tests/

const BUNDLE = new URL("../_extensions/slides-hub/bundle.ts", import.meta.url)
  .pathname;

function sh(cwd: string, cmd: string, args: string[], stdin?: string) {
  const p = new Deno.Command(cmd, {
    args,
    cwd,
    stdin: stdin === undefined ? "null" : "piped",
    stdout: "piped",
    stderr: "piped",
    env: {
      GIT_AUTHOR_NAME: "t",
      GIT_AUTHOR_EMAIL: "t@example.org",
      GIT_COMMITTER_NAME: "t",
      GIT_COMMITTER_EMAIL: "t@example.org",
    },
  }).spawn();
  if (stdin !== undefined) {
    const w = p.stdin.getWriter();
    w.write(new TextEncoder().encode(stdin));
    w.close();
  }
  return p.output().then((o) => {
    const out = new TextDecoder().decode(o.stdout);
    if (!o.success) {
      throw new Error(
        `${cmd} ${args.join(" ")}: ${new TextDecoder().decode(o.stderr)}`,
      );
    }
    return out.trim();
  });
}

function write(root: string, path: string, content: string) {
  const full = `${root}/${path}`;
  Deno.mkdirSync(full.slice(0, full.lastIndexOf("/")), { recursive: true });
  Deno.writeTextFileSync(full, content);
}

function listFiles(root: string, rel = ""): string[] {
  const out: string[] = [];
  let entries: Deno.DirEntry[];
  try {
    entries = [...Deno.readDirSync(rel ? `${root}/${rel}` : root)];
  } catch {
    return out;
  }
  for (const e of entries) {
    const p = rel ? `${rel}/${e.name}` : e.name;
    if (e.isDirectory) out.push(...listFiles(root, p));
    else out.push(p);
  }
  return out.sort();
}

async function runBundle(proj: string, outputs: string[]) {
  const o = await new Deno.Command(Deno.execPath(), {
    args: ["run", "-A", "--no-lock", BUNDLE],
    cwd: proj,
    stdout: "piped",
    stderr: "piped",
    env: {
      QUARTO_PROJECT_RENDER_ALL: "1",
      QUARTO_PROJECT_OUTPUT_DIR: `${proj}/_site`,
      QUARTO_PROJECT_OUTPUT_FILES: outputs.join("\n"),
    },
  }).output();
  const log = new TextDecoder().decode(o.stdout) +
    new TextDecoder().decode(o.stderr);
  if (!o.success) throw new Error(`bundle.ts failed:\n${log}`);
  return log;
}

function assert(cond: boolean, msg: string) {
  if (!cond) throw new Error(msg);
}

const PROJECT_YML = `project:
  type: website
slides-hub:
  exclude:
    - secret.qmd
`;

async function newProject(): Promise<{ root: string; proj: string }> {
  const root = await Deno.makeTempDir({ prefix: "slides-hub-e2e-" });
  const proj = `${root}/talk`;
  Deno.mkdirSync(proj);
  await sh(proj, "git", ["init", "-q", "-b", "main"]);
  write(proj, "_quarto.yml", PROJECT_YML);
  write(proj, ".gitignore", "/_site/\n/.quarto/\n");
  write(
    proj,
    "index.qmd",
    "---\nformat: revealjs\npagetitle: Deck\nslides-hub:\n  slug: deck\n---\n\n## Hi\n",
  );
  write(proj, "secret.qmd", "---\nformat: html\n---\n\nSecret page.\n");
  write(proj, "unrendered.qmd", "---\nformat: html\n---\n\nNot rendered.\n");
  // the rendered outputs
  write(proj, "_site/index.html", "<html><body>deck</body></html>");
  write(proj, "_site/secret.html", "<html><body>secret</body></html>");
  return { root, proj };
}

Deno.test("freeze: only rendered, non-excluded documents and site_libs", async () => {
  const { root, proj } = await newProject();
  try {
    await sh(proj, "git", ["add", "-A"]);
    await sh(proj, "git", ["commit", "-qm", "init"]);
    // untracked freeze, as Quarto leaves it
    write(proj, "_freeze/index/execute-results/html.json", "{}");
    write(proj, "_freeze/site_libs/clipboard/clipboard.min.js", "//");
    write(proj, "_freeze/secret/execute-results/html.json", "{}");
    write(proj, "_freeze/unrendered/execute-results/html.json", "{}");
    write(proj, "_freeze/deleted-talk/execute-results/html.json", "{}");

    const log = await runBundle(proj, ["_site/index.html", "_site/secret.html"]);
    const files = listFiles(`${proj}/_site/_hub/source`);
    assert(
      files.includes("_freeze/index/execute-results/html.json"),
      "the main document's freeze is bundled",
    );
    assert(
      files.includes("_freeze/site_libs/clipboard/clipboard.min.js"),
      "site_libs is bundled",
    );
    for (const f of files) {
      assert(!f.startsWith("_freeze/secret/"), `excluded doc's freeze: ${f}`);
      assert(!f.startsWith("_freeze/unrendered/"), `unrendered freeze: ${f}`);
      assert(!f.startsWith("_freeze/deleted-talk/"), `stale freeze: ${f}`);
    }
    assert(!files.includes("secret.qmd"), "excluded document");
    assert(/secret\.qmd was rendered but is excluded/.test(log), log);
  } finally {
    await Deno.remove(root, { recursive: true });
  }
});

Deno.test("symlinked parent folder of a tracked file: not followed", async () => {
  const { root, proj } = await newProject();
  try {
    write(proj, "data/x.csv", "inside\n");
    await sh(proj, "git", ["add", "-A"]);
    await sh(proj, "git", ["commit", "-qm", "init"]);
    // data/ replaced by a symlink to a folder outside the repo
    write(root, "outside/x.csv", "OUTSIDE\n");
    Deno.removeSync(`${proj}/data`, { recursive: true });
    Deno.symlinkSync(`${root}/outside`, `${proj}/data`);

    const log = await runBundle(proj, ["_site/index.html"]);
    const files = listFiles(`${proj}/_site/_hub/source`);
    assert(!files.includes("data/x.csv"), "file under a symlinked folder");
    assert(files.includes("index.qmd"), "the rest is bundled");
    assert(/data is a symlink/.test(log), log);
  } finally {
    await Deno.remove(root, { recursive: true });
  }
});

Deno.test("symlinked _freeze: not followed", async () => {
  const { root, proj } = await newProject();
  try {
    await sh(proj, "git", ["add", "-A"]);
    await sh(proj, "git", ["commit", "-qm", "init"]);
    write(root, "elsewhere/index/execute-results/html.json", "{}");
    write(root, "elsewhere/site_libs/x.js", "//");
    Deno.symlinkSync(`${root}/elsewhere`, `${proj}/_freeze`);

    const log = await runBundle(proj, ["_site/index.html"]);
    const files = listFiles(`${proj}/_site/_hub/source`);
    assert(!files.some((f) => f.startsWith("_freeze")), files.join("\n"));
    assert(/_freeze is a symlink/.test(log), log);
  } finally {
    await Deno.remove(root, { recursive: true });
  }
});

Deno.test("symlinked document freeze folder inside _freeze: not followed", async () => {
  const { root, proj } = await newProject();
  try {
    await sh(proj, "git", ["add", "-A"]);
    await sh(proj, "git", ["commit", "-qm", "init"]);
    write(root, "elsewhere/execute-results/html.json", "{}");
    Deno.mkdirSync(`${proj}/_freeze`);
    Deno.symlinkSync(`${root}/elsewhere`, `${proj}/_freeze/index`);

    const log = await runBundle(proj, ["_site/index.html"]);
    const files = listFiles(`${proj}/_site/_hub/source`);
    assert(!files.some((f) => f.startsWith("_freeze")), files.join("\n"));
    assert(/_freeze\/index is a symlink/.test(log), log);
  } finally {
    await Deno.remove(root, { recursive: true });
  }
});

Deno.test("index entry with mode 120000 (a symlink checked out as a file)", async () => {
  const { root, proj } = await newProject();
  try {
    await sh(proj, "git", ["add", "-A"]);
    const blob = await sh(proj, "git", ["hash-object", "-w", "--stdin"], "/etc/passwd");
    await sh(proj, "git", [
      "update-index",
      "--add",
      "--cacheinfo",
      `120000,${blob},link.txt`,
    ]);
    await sh(proj, "git", ["commit", "-qm", "init"]);
    // as with core.symlinks=false: a regular file in the working copy
    write(proj, "link.txt", "/etc/passwd");

    const log = await runBundle(proj, ["_site/index.html"]);
    const files = listFiles(`${proj}/_site/_hub/source`);
    assert(!files.includes("link.txt"), "mode 120000 entry");
    assert(/link\.txt is a symlink in git/.test(log), log);
  } finally {
    await Deno.remove(root, { recursive: true });
  }
});

Deno.test("credentials and keys, in any letter case, even when tracked", async () => {
  const { root, proj } = await newProject();
  try {
    const secrets = [
      ".ENV",
      "server.KEY",
      "id_rsa",
      ".git-credentials",
      ".Renviron.site",
      "credentials.json",
      "token.json",
      ".aws/credentials",
      "cert.P12",
      ".Rprofile",
    ];
    for (const s of secrets) write(proj, s, "# test\n");
    await sh(proj, "git", ["add", "-A"]);
    await sh(proj, "git", ["commit", "-qm", "init"]);
    const tracked = (await sh(proj, "git", ["ls-files"])).split("\n");
    for (const s of secrets) assert(tracked.includes(s), `${s} is tracked`);

    await runBundle(proj, ["_site/index.html"]);
    const files = listFiles(`${proj}/_site/_hub/source`);
    for (const s of secrets) assert(!files.includes(s), `${s} was bundled`);
    assert(files.includes("index.qmd") && files.includes("_quarto.yml"), files.join("\n"));
  } finally {
    await Deno.remove(root, { recursive: true });
  }
});

Deno.test("manifest from the fake render", async () => {
  const { root, proj } = await newProject();
  try {
    await sh(proj, "git", ["add", "-A"]);
    await sh(proj, "git", ["commit", "-qm", "init"]);
    await runBundle(proj, ["_site/index.html"]);
    const m = JSON.parse(
      Deno.readTextFileSync(`${proj}/_site/_hub/manifest.json`),
    );
    assert(m.schema === 1 && m.kind === "bundle", "schema/kind");
    assert(/^[0-9a-f]{40}$/.test(m.commit), "commit");
    assert(
      JSON.stringify(m.documents) ===
        JSON.stringify({ "index.qmd": { output: "index.html", formats: ["revealjs"] } }),
      JSON.stringify(m.documents),
    );
    assert(m.main === "index.qmd", "main");
    assert(m.metadata.pagetitle === "Deck", "metadata");
    assert(m.metadata["slides-hub"].slug === "deck", "slug");
  } finally {
    await Deno.remove(root, { recursive: true });
  }
});
