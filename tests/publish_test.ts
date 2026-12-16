import {
  dispatchArgs,
  hubRepoFromManifest,
  publishArgs,
  ownerRepoFromRemote,
} from "../_extensions/slides-hub/publish.ts";

function eq(actual: unknown, expected: unknown) {
  const a = JSON.stringify(actual);
  const e = JSON.stringify(expected);
  if (a !== e) throw new Error(`expected ${e}, got ${a}`);
}

Deno.test("owner/name from ssh and https remotes", () => {
  const want = "mitchelloharawild/talk-vecvec-user2026";
  for (
    const url of [
      "git@github.com:mitchelloharawild/talk-vecvec-user2026.git",
      "git@github.com:mitchelloharawild/talk-vecvec-user2026",
      "ssh://git@github.com/mitchelloharawild/talk-vecvec-user2026.git",
      "https://github.com/mitchelloharawild/talk-vecvec-user2026.git",
      "https://github.com/mitchelloharawild/talk-vecvec-user2026",
      "https://token@github.com/mitchelloharawild/talk-vecvec-user2026.git\n",
    ]
  ) eq(ownerRepoFromRemote(url), want);
  eq(ownerRepoFromRemote("https://gitlab.com/a/b.git"), null);
  eq(ownerRepoFromRemote("/home/me/repo"), null);
});

Deno.test("the hub repository comes from hub: repo: in the manifest", () => {
  eq(hubRepoFromManifest({ metadata: { hub: { repo: "someone/hub" } } }), "someone/hub");
  eq(hubRepoFromManifest({ metadata: { hub: { slug: "x" } } }), null);
  eq(hubRepoFromManifest({ metadata: { hub: { repo: "not a repo" } } }), null);
  eq(hubRepoFromManifest({ metadata: {} }), null);
  eq(hubRepoFromManifest(null), null);
});

Deno.test("dispatch arguments", () => {
  eq(dispatchArgs("o/r", "someone/hub"), [
    "workflow",
    "run",
    "sync.yml",
    "--repo",
    "someone/hub",
    "--ref",
    "main",
    "-f",
    "repo=o/r",
    "-f",
    "rebuild=false",
  ]);
});

Deno.test("publish arguments: no prompt, no browser (no wait for Pages), then extras", () => {
  eq(publishArgs([]), ["publish", "gh-pages", "--no-prompt", "--no-browser"]);
  eq(publishArgs(["--no-render"]), ["publish", "gh-pages", "--no-prompt", "--no-browser", "--no-render"]);
});
