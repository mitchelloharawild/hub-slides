// slides-hub: publish a deck, then tell the hub.
//
//   quarto run _extensions/mitchelloharawild/slides-hub/publish.ts [args]
//
// Runs `quarto publish gh-pages --no-prompt --no-browser [args]`. If that
// succeeds and `gh` is installed and signed in, starts the hub's sync workflow for this
// repo with your own gh login. The dispatch is only a hint: if it can't be
// sent, the hub's hourly run picks the deck up.

export const HUB_REPO = "mitchelloharawild/slides";
export const HUB_WORKFLOW = "sync.yml";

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

export function dispatchArgs(repo: string): string[] {
  return [
    "workflow",
    "run",
    HUB_WORKFLOW,
    "--repo",
    HUB_REPO,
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

const LATER =
  "The hub (https://slides.mitchelloharawild.com/) picks the deck up within the hour.";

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

  const run = await status("gh", dispatchArgs(repo));
  if (run.code !== 0) {
    console.log(`slides-hub publish: published, but the hub's workflow could not be started (gh exit ${run.code}). ${LATER}`);
    return;
  }
  console.log(`slides-hub publish: published, and the hub's ${HUB_WORKFLOW} was started for ${repo}.`);
}

if (import.meta.main) {
  await main();
}
