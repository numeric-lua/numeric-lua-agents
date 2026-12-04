#!/usr/bin/env bash
#
# ci-autofix-scan.sh -- list repositories whose latest main push CI is red.
#
# Read-only.  The CI auto-fixer uses this as its entry point; a human can run
# it too.  Historical tag failures and optional jobs are out of scope: the
# scan only looks at the latest push run on main.
#
# Exit status: 0 always (the report is the output); pass --fail-on-red to
# exit 1 when at least one repository is red.
set -euo pipefail

REPOS=(
  luar
  luatorch
  numlua
  luaplotlib
  tensorflow-lua
  lua-polars
  lua-notebooks
  tensorflow-lua-addons
  lua-chem
)

fail_on_red=0
[ "${1:-}" = "--fail-on-red" ] && fail_on_red=1

red=0
for repo in "${REPOS[@]}"; do
  line=$(gh run list --repo "numeric-lua/$repo" --branch main --event push \
    --limit 1 --json databaseId,workflowName,headSha,conclusion,url \
    -q '.[0] | select(.conclusion == "failure") |
        "\(.databaseId)\t\(.workflowName)\t\(.headSha[0:12])\t\(.url)"' 2>/dev/null || true)
  if [ -n "$line" ]; then
    red=$((red + 1))
    printf 'RED\t%s\t%s\n' "$repo" "$line"
  else
    printf 'OK\t%s\n' "$repo"
  fi
done

printf '\n%d red repository/repositories\n' "$red"
if [ "$fail_on_red" -eq 1 ] && [ "$red" -ne 0 ]; then
  exit 1
fi
