#!/usr/bin/env bash
# Delete remote branches already merged into a base branch. Dry run by default.
#
#   scripts/cleanup_merged_branches.sh                 # list codex/* merged into origin/main
#   scripts/cleanup_merged_branches.sh --apply         # delete them on origin
#   PATTERN='claude/*' scripts/cleanup_merged_branches.sh
#
# Only branches whose tip is an ancestor of the base are touched, so no unmerged
# work is lost. Protected names are never deleted.
set -euo pipefail

BASE="${BASE:-main}"
PATTERN="${PATTERN:-codex/*}"
APPLY="${1:-}"
PROTECTED='^(main|develop|develop-codex|develop-Claude|test)$'

git fetch --quiet origin "+refs/heads/${BASE}:refs/remotes/origin/${BASE}"
git fetch --quiet origin "+refs/heads/${PATTERN}:refs/remotes/origin/${PATTERN}"

merged=()
while read -r ref; do
  branch="${ref#refs/remotes/origin/}"
  [[ "$branch" =~ $PROTECTED ]] && continue
  if git merge-base --is-ancestor "$ref" "origin/${BASE}"; then
    merged+=("$branch")
  else
    echo "keep (not merged): $branch"
  fi
done < <(git for-each-ref --format='%(refname)' "refs/remotes/origin/${PATTERN}")

echo "${#merged[@]} branch(es) merged into ${BASE}:"
[[ ${#merged[@]} -gt 0 ]] && printf '  %s\n' "${merged[@]}"

if [[ "$APPLY" == "--apply" && ${#merged[@]} -gt 0 ]]; then
  git push origin --delete "${merged[@]}"
  git fetch --prune --quiet origin
else
  echo "Dry run. Re-run with --apply to delete them on origin."
fi
