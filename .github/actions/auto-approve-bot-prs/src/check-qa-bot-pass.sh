#!/usr/bin/env bash
# Keeps a backport head for a person unless the QA review gate gave it the bot
# pass. The gate (qa-review-gate) gives that pass only to a head the bot itself
# made, or to a rebase that left the diff unchanged. A head a person added to the backport gets a scope pass, a verdict or
# an override instead: those make the required checks green, and this approval
# would then let that person merge their own commit with no review.
#
# A repo without the gate has no `qa-review` run from GitHub Actions, so its
# backports are left for a person. Other bot PRs are not checked.
#
# Required env: GH_TOKEN (the CI read token), GITHUB_REPOSITORY, PR_NUMBER,
#               PR_BRANCH, PR_HEAD_SHA
# Writes: proceed=true|false to $GITHUB_OUTPUT (and stdout).
# Always exits 0 after validating required env.
set -euo pipefail

: "${GITHUB_REPOSITORY:?GITHUB_REPOSITORY required}"
: "${PR_NUMBER:?PR_NUMBER required}"
: "${PR_HEAD_SHA:?PR_HEAD_SHA required}"
PR_BRANCH="${PR_BRANCH:-}"

# shellcheck source=.github/actions/auto-approve-bot-prs/src/lib/log.sh
. "$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/lib/log.sh"

emit() {
  local k="$1" v="$2"
  [ -n "${GITHUB_OUTPUT:-}" ] && printf '%s=%s\n' "$k" "$v" >> "$GITHUB_OUTPUT"
  printf '%s=%s\n' "$k" "$v"
}

if [[ ! "$PR_BRANCH" =~ ^backport/ ]]; then
  emit proceed true
  exit 0
fi

# 15368 is the GitHub Actions app, the only source the gate publishes through.
# "none" means no such run; the external id of a run can be empty (a verdict).
if ! newest=$(gh api "repos/${GITHUB_REPOSITORY}/commits/${PR_HEAD_SHA}/check-runs?check_name=qa-review&filter=all&per_page=100" \
  --jq '[.check_runs[] | select(.app.id == 15368)] | if length == 0 then "none" else (max_by(.id).external_id // "") end' 2>/dev/null); then
  echo "::warning::could not read the qa-review check of PR #${PR_NUMBER}; not approving. A re-run should resolve it"
  emit proceed false
  exit 0
fi

if [ "$newest" = "none" ]; then
  echo "::warning::No qa-review check found for this head; add the qa-review gate to the repository."
  emit proceed false
  exit 0
fi

if [ "${newest%%^*}" = "qa-review-gate:bot" ]; then
  emit proceed true
  exit 0
fi

echo "::notice::PR #${PR_NUMBER}: the QA review gate did not give head '$(safe "$PR_HEAD_SHA")' the bot pass (a person pushed to the backport, or overrode the gate); not approving, it is left for a person"
emit proceed false
