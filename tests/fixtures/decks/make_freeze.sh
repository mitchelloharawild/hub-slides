#!/bin/sh
# Re-create the frozen results of the fixture deck deck-frozen. Needs R with
# knitr and rmarkdown. Only needed after editing that deck's index.qmd. Tests
# never run this: the hub never runs deck code. Quarto ignores a project under
# a hidden folder (such as .claude/worktrees/...), so it renders a copy in a
# temporary folder.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
tmp=$(mktemp -d)
cp "$here/deck-frozen/_quarto.yml" "$here/deck-frozen/index.qmd" "$tmp/"
(cd "$tmp" && quarto render)
rm -rf "$here/deck-frozen/_freeze"
cp -r "$tmp/_freeze" "$here/deck-frozen/_freeze"
rm -rf "$tmp"
