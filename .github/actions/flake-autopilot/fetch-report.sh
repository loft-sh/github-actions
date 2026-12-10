#!/usr/bin/env bash
# Resolve the nightly run RUN_ID, or the newest nightly run on REF, and download its ginkgo-report artifact into REPORT_DIR.
# Outputs run-id, run-url, run-attempt, head-sha, event, ref-name, release-branch, report-found, report-path; a missing report is not an error.
set -euo pipefail

run_id="${RUN_ID:-}"
ref="${REF:-}"
repo="${GITHUB_REPOSITORY:?GITHUB_REPOSITORY is required}"
out="${GITHUB_OUTPUT:?GITHUB_OUTPUT is required}"
report_dir="${REPORT_DIR:?REPORT_DIR is required}"
nightly="${FLAKE_AUTOPILOT_NIGHTLY_WORKFLOW-E2E Ginkgo nightly tests}"
nightly_file="${FLAKE_AUTOPILOT_NIGHTLY_WORKFLOW_FILE-e2e-ginkgo-nightly.yaml}"
default_branch="${DEFAULT_BRANCH:-main}"
release_branches="${FLAKE_AUTOPILOT_RELEASE_BRANCHES:-release-5.0}"
release_branch_format="${FLAKE_AUTOPILOT_RELEASE_BRANCH_FORMAT:-release-X.Y}"
artifact_name="${FLAKE_AUTOPILOT_REPORT_ARTIFACT-ginkgo-report}"
report_file="report.json"

fail() {
  echo "::error::$1"
  exit 1
}

# The release branch, in the repository's format, for that branch or for a version tag vX.Y.Z of it; nothing for any other ref.
release_branch_of() {
  local pattern
  pattern="$(printf '%s' "$release_branch_format" | sed -E 's/[][\\.*+?^${}()|\/]/\\&/g')"
  pattern="${pattern//X/([0-9]+)}"
  pattern="${pattern//Y/([0-9]+)}"
  if [[ "$1" =~ ^${pattern}$ ]]; then
    echo "$1"
  elif [[ "$1" =~ ^v([0-9]+)\.([0-9]+)\.[0-9]+(-[0-9A-Za-z.]+)?$ ]]; then
    local branch="${release_branch_format/X/${BASH_REMATCH[1]}}"
    echo "${branch/Y/${BASH_REMATCH[2]}}"
  fi
}

if [[ -z "$run_id" ]]; then
  [[ -n "$ref" ]] || fail "RUN_ID or REF is required"
  [[ -n "$(release_branch_of "$ref")" ]] || fail "REF must be a release branch in the form $release_branch_format or a version tag such as v5.0.0-rc.7, got '$ref'"
  ref_query="$(jq -rn --arg r "$ref" '$r|@uri')"
  newest="$(gh api "repos/$repo/actions/workflows/$nightly_file/runs?branch=$ref_query&status=completed&per_page=1" | jq -r '.workflow_runs[0] // empty | "\(.id) \(.conclusion)"')" ||
    fail "could not list the nightly runs on '$ref' in $repo"
  [[ -n "$newest" ]] || fail "no finished nightly run on '$ref'"
  run_id="${newest%% *}"
  [[ "${newest#* }" == "failure" ]] ||
    fail "the newest nightly run on '$ref', $run_id, concluded '${newest#* }'; give run-id to read an older one"
fi

[[ "$run_id" =~ ^[0-9]+$ ]] || fail "RUN_ID must be a workflow run id (digits), got '$run_id'"

run_json="$(gh api "repos/$repo/actions/runs/$run_id")" || fail "could not read run $run_id in $repo"

name="$(jq -r '.name // ""' <<<"$run_json")"
conclusion="$(jq -r '.conclusion // ""' <<<"$run_json")"
head_branch="$(jq -r '.head_branch // ""' <<<"$run_json")"
head_sha="$(jq -r '.head_sha // ""' <<<"$run_json")"
run_url="$(jq -r '.html_url // ""' <<<"$run_json")"
run_attempt="$(jq -r '.run_attempt // 1' <<<"$run_json")"
event="$(jq -r '.event // ""' <<<"$run_json")"
head_repo="$(jq -r '.head_repository.full_name // ""' <<<"$run_json")"

[[ "$name" == "$nightly" ]] || fail "run $run_id is '$name', not '$nightly'"
[[ "$head_repo" == "$repo" ]] || fail "run $run_id ran for '$head_repo', not '$repo'"
release_branch=""
if [[ "$head_branch" != "$default_branch" ]]; then
  # A run on a release line is read only when a person started the autopilot, and only when its commit is on that
  # release branch: a tag can point at any commit.
  release_branch="$(release_branch_of "$head_branch")"
  [[ -n "$release_branch" && "${ALLOW_DISPATCHED:-false}" == "true" ]] || fail "run $run_id ran on '$head_branch', not '$default_branch'"
  [[ " ${release_branches//,/ } " == *" $release_branch "* ]] ||
    fail "run $run_id ran on '$head_branch'; the flake autopilot reads release runs only for: $release_branches"
  on_branch="$(gh api "repos/$repo/compare/$head_sha...$release_branch" | jq -r '.status // ""')" ||
    fail "could not compare the commit of run $run_id with '$release_branch'"
  [[ "$on_branch" == "ahead" || "$on_branch" == "identical" ]] ||
    fail "run $run_id ran at ${head_sha:0:12}, which is not a commit of '$release_branch'"
fi
[[ "$conclusion" == "failure" ]] || fail "run $run_id concluded '$conclusion', the flake autopilot only reacts to 'failure'"
if [[ "$event" != "schedule" ]]; then
  # A nightly started by hand counts only when the autopilot was started by hand too (a person asked for it).
  [[ "$event" == "workflow_dispatch" && "${ALLOW_DISPATCHED:-false}" == "true" ]] ||
    fail "run $run_id was triggered by '$event', the flake autopilot only reads scheduled nightlies, or a hand-dispatched one when a person started the autopilot"
fi

mkdir -p "$report_dir"
report_found=false
skip_reason=""
if [[ "$run_attempt" != 1 ]]; then
  skip_reason="attempt $run_attempt re-ran only the previous failures, so its report cannot be classified"
  echo "::notice::run $run_id: $skip_reason"
elif gh run download "$run_id" --repo "$repo" --name "$artifact_name" --dir "$report_dir" 2>"$report_dir/download.log"; then
  if [[ -s "$report_dir/$report_file" ]]; then
    report_found=true
  fi
else
  echo "::notice::artifact '$artifact_name' not found on run $run_id: $(tr '\n' ' ' <"$report_dir/download.log")"
fi
rm -f "$report_dir/download.log"

{
  echo "run-id=$run_id"
  echo "run-url=$run_url"
  echo "run-attempt=$run_attempt"
  echo "head-sha=$head_sha"
  echo "event=$event"
  echo "ref-name=$head_branch"
  echo "release-branch=$release_branch"
  echo "report-found=$report_found"
  if [[ "$report_found" == true ]]; then
    echo "report-path=$report_dir/$report_file"
  fi
} >>"$out"

if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
  {
    echo "## Flake autopilot"
    echo
    echo "- Nightly run: [$run_id]($run_url), attempt $run_attempt, event \`$event\`, commit \`${head_sha:0:12}\`"
    if [[ -n "$release_branch" ]]; then
      echo "- Release run on \`$head_branch\` (\`$release_branch\`): triage only, no fix PR, no ticket and no reruns."
    fi
    if [[ "$report_found" == true ]]; then
      echo "- Ginkgo report: found ($(wc -c <"$report_dir/$report_file" | tr -d ' ') bytes)"
    elif [[ -n "$skip_reason" ]]; then
      echo "- Skipped: $skip_reason."
    else
      echo "- Ginkgo report: **missing**. The run has no \`$artifact_name\` artifact: it broke before Ginkgo wrote one, the upload failed, or the artifact expired. Stopping."
    fi
  } >>"$GITHUB_STEP_SUMMARY"
fi

if [[ "$report_found" != true ]]; then
  echo "no ginkgo report on run $run_id; nothing to classify"
fi
