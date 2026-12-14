#!/usr/bin/env bash
# Add a backport-to-* label for every supported release line to a CI pull request
# into the default branch, so a CI fix merged to main also reaches the release
# branches (DEVOPS-2150). The existing backport workflow opens the backport pull
# requests when the pull request merges; this action only labels.
#
# Supported lines come from the product lifecycle document that
# backport-legacy-allowlist and the CVE remediation agent already read
# (https://www.vcluster.com/docs/api/lifecycle/{platform,vcluster}.json): a line
# is supported while today is before its eolDate. Security-only lines (today on
# or after eosDate) are included unless INCLUDE_SECURITY_ONLY is false, because
# their security releases need working CI too (DEVOPS-1888).
#
# A CI pull request is one whose title matches TITLE_REGEX or that changes a
# file under one of CI_PATHS. Every expected miss logs a notice or a warning
# with a remedy and exits 0: this action never fails the pull request. Re-runs
# are no-ops: labels already on the pull request are left alone, and labels are
# only ever added, never removed.
#
# Required environment variables:
#   REPO            owner/repo of the pull request
#   PR_NUMBER       pull request number
#   LIFECYCLE_URL   lifecycle JSON, shape {versions:[{version,eosDate,eolDate}]}
#   LABEL_PATTERN   backport label with a {line} placeholder, e.g.
#                   backport-to-release-{line} or backport-to-v{line}
#   GH_TOKEN        token for gh (pull-requests: write, contents: read)
#
# Optional environment variables:
#   BRANCH_PATTERN         release branch with a {line} placeholder; default is
#                          LABEL_PATTERN without its backport-to- prefix
#   INCLUDE_SECURITY_ONLY  true (default) or false
#   INCLUDE_BOT_AUTHORS    false (default) or true; Renovate and other bot pull
#                          requests touch .github/ on every dependency bump
#   TITLE_REGEX            extended regex, matched case-insensitively
#   CI_PATHS               newline-separated path prefixes
#   SKIP_LABEL             label that opts a pull request out (default no-ci-backport)
#   TODAY                  YYYY-MM-DD override for tests (default: UTC today)
#   GITHUB_OUTPUT, GITHUB_STEP_SUMMARY  set by Actions; /dev/null off-CI
set -uo pipefail

LABEL_PREFIX="backport-to-"
BRANCH_PATTERN="${BRANCH_PATTERN:-}"
INCLUDE_SECURITY_ONLY="${INCLUDE_SECURITY_ONLY:-true}"
INCLUDE_BOT_AUTHORS="${INCLUDE_BOT_AUTHORS:-false}"
TITLE_REGEX="${TITLE_REGEX:-^(ci(\([^)]*\))?!?:|fix\(ci[^)]*\)!?:)}"
CI_PATHS="${CI_PATHS:-.github/
e2e/setup/}"
SKIP_LABEL="${SKIP_LABEL:-no-ci-backport}"
TODAY="${TODAY:-$(date -u +%Y-%m-%d)}"
GITHUB_OUTPUT="${GITHUB_OUTPUT:-/dev/null}"
GITHUB_STEP_SUMMARY="${GITHUB_STEP_SUMMARY:-/dev/null}"

IS_CI=false
LINES_JSON="[]"

emit() {
  {
    echo "is-ci=$IS_CI"
    echo "lines=$LINES_JSON"
    echo "labels-added=$1"
  } >>"$GITHUB_OUTPUT"
}

# finish <notice|warning> <message>: log, write the outputs with nothing added, exit 0.
finish() {
  echo "::$1::$2"
  echo "$2" >>"$GITHUB_STEP_SUMMARY"
  emit "[]"
  exit 0
}

# --- inputs -----------------------------------------------------------------
for var in REPO PR_NUMBER LIFECYCLE_URL LABEL_PATTERN; do
  if [ -z "${!var:-}" ]; then
    finish warning "ci-backport-labels: $var is empty, so no backport labels were added. Remedy: set the matching input in the calling workflow."
  fi
done
if ! [[ "$PR_NUMBER" =~ ^[0-9]+$ ]]; then
  finish warning "ci-backport-labels: pr-number '$PR_NUMBER' is not a number, so no backport labels were added. Remedy: pass github.event.pull_request.number."
fi
if [[ "$LABEL_PATTERN" != *"{line}"* ]]; then
  finish warning "ci-backport-labels: label-pattern '$LABEL_PATTERN' has no {line} placeholder, so no backport labels were added. Remedy: use a pattern such as backport-to-release-{line}."
fi
if [ -z "$BRANCH_PATTERN" ]; then
  if [[ "$LABEL_PATTERN" != "$LABEL_PREFIX"* ]]; then
    finish warning "ci-backport-labels: cannot derive the release branch from label-pattern '$LABEL_PATTERN', so no backport labels were added. Remedy: set branch-pattern, e.g. release-{line}."
  fi
  BRANCH_PATTERN="${LABEL_PATTERN#"$LABEL_PREFIX"}"
fi

# --- the pull request, read live so a re-run sees current labels -------------
if ! pr_json="$(gh api "repos/$REPO/pulls/$PR_NUMBER" 2>/dev/null)" || [ -z "$pr_json" ]; then
  finish warning "ci-backport-labels: could not read $REPO#$PR_NUMBER, so no backport labels were added. Remedy: give the job pull-requests: read; the next push or title edit re-runs it, or add the backport-to-* labels by hand."
fi
if ! fields="$(jq -r '[.state, .base.ref, .base.repo.default_branch, .user.type] | map(. // "") | @tsv' <<<"$pr_json" 2>/dev/null)"; then
  finish warning "ci-backport-labels: the GitHub response for $REPO#$PR_NUMBER was not readable, so no backport labels were added. Remedy: re-run the job, or add the backport-to-* labels by hand."
fi
IFS=$'\t' read -r state base default_branch author_type <<<"$fields"
title="$(jq -r '.title // ""' <<<"$pr_json")"
existing="$(jq -r '.labels[]?.name // empty' <<<"$pr_json")"

if [ "$state" != "open" ]; then
  finish notice "ci-backport-labels: $REPO#$PR_NUMBER is $state, nothing to label."
fi
if [ -z "$default_branch" ] || [ "$base" != "$default_branch" ]; then
  finish notice "ci-backport-labels: $REPO#$PR_NUMBER targets '$base', not the default branch, so it is not a source for backports."
fi
if grep -Fxq -- "$SKIP_LABEL" <<<"$existing"; then
  finish notice "ci-backport-labels: $REPO#$PR_NUMBER carries '$SKIP_LABEL', so no backport labels are added. Remove that label to opt back in."
fi
if [ "$author_type" = "Bot" ] && [ "$INCLUDE_BOT_AUTHORS" != "true" ]; then
  finish notice "ci-backport-labels: $REPO#$PR_NUMBER is authored by a bot, so it is skipped. Add the backport-to-* labels by hand if this change must reach the release lines."
fi

# --- is it a CI pull request? -------------------------------------------------
reason=""
if grep -Eiq -- "$TITLE_REGEX" <<<"$title"; then
  reason="its title matches '$TITLE_REGEX'"
else
  if ! files="$(gh api --paginate "repos/$REPO/pulls/$PR_NUMBER/files?per_page=100" --jq '.[] | .filename, (.previous_filename // empty)' 2>/dev/null)"; then
    finish warning "ci-backport-labels: could not list the files of $REPO#$PR_NUMBER, so it was not classified and no backport labels were added. Remedy: re-run the job, or add the backport-to-* labels by hand if it changes CI."
  fi
  while IFS= read -r file; do
    [ -n "$file" ] || continue
    while IFS= read -r prefix; do
      [ -n "$prefix" ] || continue
      if [[ "$file" == "$prefix"* ]]; then
        reason="it changes $file"
        break 2
      fi
    done <<<"$CI_PATHS"
  done <<<"$files"
fi
if [ -z "$reason" ]; then
  finish notice "ci-backport-labels: $REPO#$PR_NUMBER is not a CI pull request (title and changed files do not match), nothing to label."
fi
IS_CI=true
echo "$REPO#$PR_NUMBER is a CI pull request: $reason"

# --- supported release lines --------------------------------------------------
if ! doc="$(curl -fsSL --max-time 20 "$LIFECYCLE_URL" 2>/dev/null)" || [ -z "$doc" ]; then
  finish warning "ci-backport-labels: could not read release lines from $LIFECYCLE_URL, so no backport labels were added to $REPO#$PR_NUMBER. Remedy: add a backport-to-* label for each supported line by hand, or re-run the job once the lifecycle endpoint answers."
fi
# Any unreadable entry rejects the whole document, so a line is never dropped
# silently by a malformed response.
if ! lines="$(jq -r --arg today "$TODAY" --arg sec "$INCLUDE_SECURITY_ONLY" '
    def isdate: type == "string" and test("^[0-9]{4}-[0-9]{2}-[0-9]{2}$");
    if (.versions | type) != "array" or (.versions | length) == 0 then error("no versions") else . end
    | [ .versions[]
        | if type == "object"
             and (.version | type == "string" and test("^[0-9]+\\.[0-9]+\\.[0-9]+$"))
             and (.eolDate | isdate) and (.eosDate | isdate)
          then . else error("unreadable entry") end
        | select($today < .eolDate)
        | select($sec == "true" or $today < .eosDate)
        | .version | split(".")[0:2] | join(".") ]
    | unique | sort_by(split(".") | map(tonumber)) | reverse | .[]' <<<"$doc" 2>/dev/null)"; then
  finish warning "ci-backport-labels: the lifecycle document at $LIFECYCLE_URL is not readable, so no backport labels were added to $REPO#$PR_NUMBER. Remedy: add a backport-to-* label for each supported line by hand, and report the document to the docs owners."
fi
if [ -z "$lines" ]; then
  finish notice "ci-backport-labels: $LIFECYCLE_URL lists no supported release lines on $TODAY, nothing to label."
fi
LINES_JSON="$(jq -R . <<<"$lines" | jq -cs .)"

# --- labels to add --------------------------------------------------------------
want=()
while IFS= read -r line; do
  label="${LABEL_PATTERN//\{line\}/$line}"
  branch="${BRANCH_PATTERN//\{line\}/$line}"
  if grep -Fxq -- "$label" <<<"$existing"; then
    echo "$label is already on $REPO#$PR_NUMBER"
    continue
  fi
  if ! err="$(gh api "repos/$REPO/branches/$branch" --silent 2>&1)"; then
    if [[ "$err" == *"404"* || "$err" == *"Not Found"* ]]; then
      echo "::notice::ci-backport-labels: line $line is supported but $REPO has no branch $branch, so $label was not added. No action needed until the branch is cut; then add the label by hand or push to re-run."
    else
      echo "::warning::ci-backport-labels: could not check branch $branch in $REPO, so $label was not added. Remedy: add $label by hand, or re-run the job."
    fi
    continue
  fi
  want+=("$label")
done <<<"$lines"

if [ "${#want[@]}" -eq 0 ]; then
  echo "ci-backport-labels: $REPO#$PR_NUMBER already has every applicable backport label." >>"$GITHUB_STEP_SUMMARY"
  echo "Nothing to add."
  emit "[]"
  exit 0
fi

added_json="$(printf '%s\n' "${want[@]}" | jq -R . | jq -cs .)"
if ! jq -n --argjson labels "$added_json" '{labels: $labels}' |
  gh api -X POST "repos/$REPO/issues/$PR_NUMBER/labels" --input - >/dev/null 2>&1; then
  finish warning "ci-backport-labels: could not add $(IFS=,; echo "${want[*]}") to $REPO#$PR_NUMBER. Remedy: give the job pull-requests: write (a fork pull request gets a read-only token), or add the labels by hand."
fi
echo "Added ${want[*]} to $REPO#$PR_NUMBER ($reason)."
echo "ci-backport-labels: added ${want[*]} to $REPO#$PR_NUMBER because $reason. The backport workflow opens the backport pull requests when it merges." >>"$GITHUB_STEP_SUMMARY"
emit "$added_json"
