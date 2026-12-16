// slides-hub: publish a deck, then tell the hub.
//
//   quarto run _extensions/mitchelloharawild/slides-hub/publish.ts [args]
//
// Runs `quarto publish gh-pages --no-prompt --no-browser [args]`. If that
// succeeds, the deck names its hub (`hub: repo: owner/name`), and `gh` is
// installed and signed in, starts that hub's sync workflow for this repo with
// your own gh login. The dispatch is only a hint: if it can't be sent, the
// hub's own scheduled run picks the deck up.

export const HUB_WORKFLOW = "sync.yml";

/** The hub repository (`owner/name`) a bundle manifest's metadata names with
 * `hub: repo:`, or null. */
export function hubRepoFromManifest(manifest: unknown): string | null {
  const meta = (manifest as { metadata?: Record<string, unknown> } | null)?.metadata;
  const hub = meta?.hub as Record<string, unknown> | undefined;
  const repo = hub && typeof hub === "object" ? hub.repo : undefined;
  return typeof repo === "string" && /^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repo)
    ? repo
    : null;
}

/** `<owner>/<name>` from a GitHub remote URL (ssh or https), or null. */
export function ownerRepoFromRemote(url: string): string | null {
  const u = url.trim();
  const m = u.match(
    /^(?:https?:\/\/(?:[^@/]+@)?github\.com\/|ssh:\/\/git@github\.com(?::\d+)?\/|git@github\.com:)([A-Za-z0-9_.-]+)\/([A-Za-z0-9_.-]+?)(?:\.git)?\/?$/,
  );
  return m ? `${m[1]}/${m[2]}` : null;
}

export function publishArgs(extra: string[]): string[] {
  return [
    "publish",
    "gh-pages",
    "--no-prompt",
    // Talk repos' own GitHub Pages sites are off (the hub serves the decks);
    // without this, quarto polls <site>/.nojekyll for up to 5 minutes after
    // pushing.
    "--no-browser",
    ...extra,
  ];
}

export function dispatchArgs(repo: string, hubRepo: string): string[] {
  return [
    "workflow",
    "run",
    HUB_WORKFLOW,
    "--repo",
    hubRepo,
    "--ref",
    "main",
    "-f",
    `repo=${repo}`,
    "-f",
    "rebuild=false",
  ];
}

async function status(
  cmd: string,
  args: string[],
  quiet = false,
): Promise<{ code: number; stdout: string; missing: boolean }> {
  try {
    const out = await new Deno.Command(cmd, {
      args,
      stdin: "inherit",
      stdout: quiet ? "piped" : "inherit",
      stderr: quiet ? "piped" : "inherit",
    }).output();
    return {
      code: out.code,
      stdout: quiet ? new TextDecoder().decode(out.stdout) : "",
      missing: false,
    };
  } catch (e) {
    if (e instanceof Deno.errors.NotFound) {
      return { code: 127, stdout: "", missing: true };
    }
    throw e;
  }
}

const LATER = "The hub picks the deck up on its next scheduled run.";

/** The hub named by the deck, from the manifest the render just wrote. */
async function hubRepo(): Promise<string | null> {
  const info = await status("quarto", ["inspect", "."], true);
  if (info.code !== 0) return null;
  let outDir = "_site";
  try {
    const cfg = JSON.parse(info.stdout)?.config?.project?.["output-dir"];
    if (typeof cfg === "string" && cfg) outDir = cfg;
  } catch {
    return null;
  }
  try {
    return hubRepoFromManifest(
      JSON.parse(await Deno.readTextFile(`${outDir}/_hub/manifest.json`)),
    );
  } catch {
    return null;
  }
}

async function main() {
  const pub = await status("quarto", publishArgs(Deno.args));
  if (pub.missing) {
    console.error("slides-hub publish: quarto was not found on PATH.");
    Deno.exit(127);
  }
  if (pub.code !== 0) {
    console.error(
      `slides-hub publish: quarto publish failed (exit ${pub.code}); the hub was not told.`,
    );
    Deno.exit(pub.code);
  }

  const hub = await hubRepo();
  if (!hub) {
    console.log(
      "slides-hub publish: published. The deck doesn't name its hub (`hub: repo: owner/name`), so no hub was told.",
    );
    return;
  }

  const remote = await status("git", ["remote", "get-url", "origin"], true);
  const repo = remote.code === 0 ? ownerRepoFromRemote(remote.stdout) : null;
  if (!repo) {
    console.log(
      `slides-hub publish: published, but origin isn't a GitHub repository URL, so the hub was not told. ${LATER}`,
    );
    return;
  }

  const auth = await status("gh", ["auth", "status"], true);
  if (auth.missing) {
    console.log(`slides-hub publish: published. gh is not installed, so the hub was not told. ${LATER}`);
    return;
  }
  if (auth.code !== 0) {
    console.log(`slides-hub publish: published. gh is not signed in (gh auth login), so the hub was not told. ${LATER}`);
    return;
  }

  const run = await status("gh", dispatchArgs(repo, hub));
  if (run.code !== 0) {
    console.log(`slides-hub publish: published, but the hub's workflow could not be started (gh exit ${run.code}). ${LATER}`);
    return;
  }
  console.log(`slides-hub publish: published, and ${hub}'s ${HUB_WORKFLOW} was started for ${repo}.`);
}

if (import.meta.main) {
  await main();
}
