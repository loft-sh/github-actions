#!/usr/bin/env bats

SCRIPT="$BATS_TEST_DIRNAME/../fetch-report.sh"

# The script reaches GitHub only through gh; this stub answers `gh api` with RUN_JSON, a run listing with RUNS_JSON, a
# compare with COMPARE_STATUS, and `gh run download` with FAKE_REPORT. Every call is logged to GH_CALLS.
setup() {
  export GITHUB_OUTPUT GITHUB_STEP_SUMMARY REPORT_DIR STUB_DIR RUN_JSON FAKE_REPORT RUNS_JSON COMPARE_STATUS GH_CALLS
  GH_CALLS="$(mktemp)"
  RUNS_JSON='{"workflow_runs":[]}'
  COMPARE_STATUS=ahead
  GITHUB_OUTPUT="$(mktemp)"
  GITHUB_STEP_SUMMARY="$(mktemp)"
  REPORT_DIR="$(mktemp -d)"
  STUB_DIR="$(mktemp -d)"
  FAKE_REPORT="$(mktemp)"
  echo '[{"SuiteDescription":"vCluster Platform E2E Suite","SuiteSucceeded":false,"SpecReports":[]}]' > "$FAKE_REPORT"
  RUN_JSON="$(run_json failure)"
  cat > "$STUB_DIR/gh" <<'EOF'
#!/usr/bin/env bash
echo "$*" >> "$GH_CALLS"
case "$1 $2" in
  "api repos/loft-sh/loft-enterprise/actions/workflows/"*)
    printf '%s' "$RUNS_JSON" ;;
  "api repos/loft-sh/loft-enterprise/compare/"*)
    if [[ "$COMPARE_STATUS" == fail ]]; then echo "HTTP 404: Not Found" >&2; exit 1; fi
    printf '{"status":"%s"}' "$COMPARE_STATUS" ;;
  "api repos/loft-sh/loft-enterprise/actions/runs/"*)
    if [[ -n "${GH_API_FAIL:-}" ]]; then echo "HTTP 404: Not Found" >&2; exit 1; fi
    printf '%s' "$RUN_JSON" ;;
  "run download")
    dir=""
    while [[ $# -gt 0 ]]; do [[ "$1" == --dir ]] && dir="$2"; shift; done
    if [[ -s "$FAKE_REPORT" ]]; then
      mkdir -p "$dir" && cp "$FAKE_REPORT" "$dir/report.json"
    else
      echo "no artifact matches any of the names or patterns provided" >&2
      exit 1
    fi ;;
  *) echo "unexpected gh call: $*" >&2; exit 2 ;;
esac
EOF
  chmod +x "$STUB_DIR/gh"
  export PATH="$STUB_DIR:$PATH"
  export GITHUB_REPOSITORY=loft-sh/loft-enterprise
  export RUN_ID=39697400024
}

teardown() {
  rm -rf "$GITHUB_OUTPUT" "$GITHUB_STEP_SUMMARY" "$REPORT_DIR" "$STUB_DIR" "$FAKE_REPORT" "$GH_CALLS"
}

run_json() {
  jq -cn --arg c "$1" --arg n "${2:-E2E Ginkgo nightly tests}" --arg b "${3:-main}" --arg r "${4:-loft-sh/loft-enterprise}" --arg e "${5:-schedule}" \
    '{name:$n, conclusion:$c, head_branch:$b, head_sha:"38921f0e28abcdef", html_url:"https://github.com/loft-sh/loft-enterprise/actions/runs/39697400024", run_attempt:1, event:$e, head_repository:{full_name:$r}}'
}

get_output() {
  sed -n "s/^$1=//p" "$GITHUB_OUTPUT"
}

@test "a failed nightly on main with a report resolves and downloads it" {
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(get_output run-id)" = "39697400024" ]
  [ "$(get_output head-sha)" = "38921f0e28abcdef" ]
  [ "$(get_output event)" = "schedule" ]
  [ "$(get_output report-found)" = "true" ]
  [ "$(get_output report-path)" = "$REPORT_DIR/report.json" ]
  grep -q "Ginkgo report: found" "$GITHUB_STEP_SUMMARY"
}

@test "a failed nightly without a report succeeds, reports report-found=false and says so in the summary" {
  : > "$FAKE_REPORT"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(get_output report-found)" = "false" ]
  [ -z "$(get_output report-path)" ]
  grep -q "Ginkgo report: \*\*missing\*\*" "$GITHUB_STEP_SUMMARY"
  [[ "$output" == *"::notice::artifact 'ginkgo-report' not found"* ]]
}

@test "a re-run attempt is skipped because its report holds only the previous failures" {
  RUN_JSON="$(run_json failure | jq -c '.run_attempt = 2')"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(get_output report-found)" = "false" ]
  [ "$(get_output run-attempt)" = "2" ]
  grep -q "Skipped: attempt 2 re-ran only the previous failures" "$GITHUB_STEP_SUMMARY"
}

@test "a successful run is refused" {
  RUN_JSON="$(run_json success)"
  run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::run 39697400024 concluded 'success'"* ]]
  [ ! -s "$GITHUB_OUTPUT" ]
}

@test "a run of another workflow is refused" {
  RUN_JSON="$(run_json failure "E2E Ginkgo test suites")"
  run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::run 39697400024 is 'E2E Ginkgo test suites', not 'E2E Ginkgo nightly tests'"* ]]
}

@test "a run on a branch other than main is refused" {
  RUN_JSON="$(run_json failure "E2E Ginkgo nightly tests" "release-4.12")"
  run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::run 39697400024 ran on 'release-4.12', not 'main'"* ]]
}

@test "a run from a fork is refused" {
  RUN_JSON="$(run_json failure "E2E Ginkgo nightly tests" main someone/loft-enterprise)"
  run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::run 39697400024 ran for 'someone/loft-enterprise'"* ]]
}

@test "a non-numeric run id is refused before any API call" {
  RUN_ID="39697400024; rm -rf /" run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::RUN_ID must be a workflow run id"* ]]
}

@test "a failing gh api call exits 1 with an error and writes no outputs" {
  GH_API_FAIL=1 run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::could not read run 39697400024"* ]]
  [ ! -s "$GITHUB_OUTPUT" ]
}

release_run() {
  run_json failure "E2E Ginkgo nightly tests" "$1" loft-sh/loft-enterprise workflow_dispatch
}

@test "a release run is read when a person started the autopilot and its commit is on the release branch" {
  RUN_JSON="$(release_run v5.0.0-rc.7)"
  export ALLOW_DISPATCHED=true
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(get_output ref-name)" = "v5.0.0-rc.7" ]
  [ "$(get_output release-branch)" = "release-5.0" ]
  [ "$(get_output report-found)" = "true" ]
  grep -q "api repos/loft-sh/loft-enterprise/compare/38921f0e28abcdef...release-5.0" "$GH_CALLS"
  grep -q "Release run on \`v5.0.0-rc.7\` (\`release-5.0\`): triage only" "$GITHUB_STEP_SUMMARY"
  RUN_JSON="$(release_run release-5.0)"
  COMPARE_STATUS=identical run bash "$SCRIPT"
  [ "$status" -eq 0 ]
}

@test "an alpha tag and the final tag of the release line are read like a release candidate" {
  export ALLOW_DISPATCHED=true
  for tag in v5.0.0-alpha.12 v5.0.0 v5.0.3; do
    : > "$GITHUB_OUTPUT"
    RUN_JSON="$(release_run "$tag")"
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [ "$(get_output ref-name)" = "$tag" ]
    [ "$(get_output release-branch)" = "release-5.0" ]
  done
  : > "$GITHUB_OUTPUT"
  RUN_JSON="$(release_run v5.0.0-alpha.12)"
  FLAKE_AUTOPILOT_RELEASE_BRANCHES="" run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(get_output release-branch)" = "release-5.0" ]
}

@test "a run on main names no release branch and asks for no compare" {
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(get_output ref-name)" = "main" ]
  [ -z "$(get_output release-branch)" ]
  [ "$(grep -c compare "$GH_CALLS")" -eq 0 ]
  [ "$(grep -c "Release run" "$GITHUB_STEP_SUMMARY")" -eq 0 ]
}

@test "a release run is refused by the automatic trigger" {
  RUN_JSON="$(release_run v5.0.0-rc.7)"
  run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::run 39697400024 ran on 'v5.0.0-rc.7', not 'main'"* ]]
  [ "$(grep -c compare "$GH_CALLS")" -eq 0 ]
}

@test "a release run whose commit is not on its release branch is refused" {
  RUN_JSON="$(release_run v5.0.0-rc.7)"
  export ALLOW_DISPATCHED=true
  for status_value in diverged behind ""; do
    COMPARE_STATUS="$status_value" run bash "$SCRIPT"
    [ "$status" -eq 1 ]
    [[ "$output" == *"::error::run 39697400024 ran at 38921f0e28ab, which is not a commit of 'release-5.0'"* ]]
  done
  COMPARE_STATUS=fail run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::could not compare the commit of run 39697400024 with 'release-5.0'"* ]]
  [ ! -s "$GITHUB_OUTPUT" ]
}

@test "a release line outside the allowed ones and a ref that is no release are refused" {
  export ALLOW_DISPATCHED=true
  RUN_JSON="$(release_run v4.12.3)"
  run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::run 39697400024 ran on 'v4.12.3'; the flake autopilot reads release runs only for: release-5.0"* ]]
  RUN_JSON="$(release_run release-5.00)"
  run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  RUN_JSON="$(release_run someone/feature)"
  run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::run 39697400024 ran on 'someone/feature', not 'main'"* ]]
  RUN_JSON="$(release_run v4.12.3)"
  FLAKE_AUTOPILOT_RELEASE_BRANCHES="release-5.0,release-4.12" run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(get_output release-branch)" = "release-4.12" ]
}

@test "a ref resolves to its newest finished nightly run" {
  RUN_JSON="$(release_run v5.0.0-rc.7)"
  RUNS_JSON='{"workflow_runs":[{"id":39697400024,"conclusion":"failure"}]}'
  export ALLOW_DISPATCHED=true
  RUN_ID="" REF=v5.0.0-rc.7 run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(get_output run-id)" = "39697400024" ]
  [ "$(get_output release-branch)" = "release-5.0" ]
  grep -q "api repos/loft-sh/loft-enterprise/actions/workflows/e2e-ginkgo-nightly.yaml/runs?branch=v5.0.0-rc.7&status=completed&per_page=1" "$GH_CALLS"
}

@test "a ref whose newest run passed, has no run, or is no release is refused" {
  export ALLOW_DISPATCHED=true
  RUNS_JSON='{"workflow_runs":[{"id":39697400024,"conclusion":"success"}]}'
  RUN_ID="" REF=v5.0.0-rc.7 run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::the newest nightly run on 'v5.0.0-rc.7', 39697400024, concluded 'success'; give run-id to read an older one"* ]]
  RUNS_JSON='{"workflow_runs":[]}'
  RUN_ID="" REF=release-5.0 run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::no finished nightly run on 'release-5.0'"* ]]
  : > "$GH_CALLS"
  RUN_ID="" REF='main&event=x' run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::REF must be a release branch in the form release-X.Y or a version tag"* ]]
  [ ! -s "$GH_CALLS" ]
  RUN_ID="" REF="" run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::RUN_ID or REF is required"* ]]
}

@test "a hand-dispatched nightly is refused by the automatic trigger, even by run id" {
  RUN_JSON="$(run_json failure "E2E Ginkgo nightly tests" main loft-sh/loft-enterprise workflow_dispatch)"
  run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::run 39697400024 was triggered by 'workflow_dispatch'"* ]]
  export ALLOW_DISPATCHED=false
  run bash "$SCRIPT"
  [ "$status" -eq 1 ]
}

@test "a hand-dispatched nightly is accepted when a person started the autopilot" {
  RUN_JSON="$(run_json failure "E2E Ginkgo nightly tests" main loft-sh/loft-enterprise workflow_dispatch)"
  export ALLOW_DISPATCHED=true
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(get_output event)" = "workflow_dispatch" ]
  [ "$(get_output report-found)" = "true" ]
  RUN_JSON="$(run_json failure "E2E Ginkgo nightly tests" main loft-sh/loft-enterprise pull_request)"
  run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"was triggered by 'pull_request'"* ]]
}

@test "the nightly workflow name and the report artifact are the repository's settings" {
  export FLAKE_AUTOPILOT_NIGHTLY_WORKFLOW="vCluster Pro E2E Nightly (e2e)"
  export FLAKE_AUTOPILOT_REPORT_ARTIFACT="oss-ginkgo-report"
  RUN_JSON="$(run_json failure 'vCluster Pro E2E Nightly (e2e)')"
  : > "$FAKE_REPORT"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [[ "$output" == *"::notice::artifact 'oss-ginkgo-report' not found"* ]]
  RUN_JSON="$(run_json failure)"
  run bash "$SCRIPT"
  [ "$status" -ne 0 ]
  [[ "$output" == *"not 'vCluster Pro E2E Nightly (e2e)'"* ]]
}

@test "a vcluster-pro release line is named vX.Y: its branch and its tags are read with that format" {
  export ALLOW_DISPATCHED=true FLAKE_AUTOPILOT_RELEASE_BRANCH_FORMAT=vX.Y FLAKE_AUTOPILOT_RELEASE_BRANCHES=v0.38
  for ref in v0.38.1-rc.1 v0.38.0 v0.38; do
    : > "$GITHUB_OUTPUT"
    RUN_JSON="$(release_run "$ref")"
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [ "$(get_output ref-name)" = "$ref" ]
    [ "$(get_output release-branch)" = "v0.38" ]
  done
  grep -q "api repos/loft-sh/loft-enterprise/compare/38921f0e28abcdef...v0.38" "$GH_CALLS"
  RUN_JSON="$(release_run v5.0.0-rc.7)"
  run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"the flake autopilot reads release runs only for: v0.38"* ]]
  RUN_JSON="$(release_run release-5.0)"
  run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"ran on 'release-5.0', not 'main'"* ]]
}

@test "a ref that fits neither the release branch format nor a version tag is refused by name" {
  export FLAKE_AUTOPILOT_RELEASE_BRANCH_FORMAT=vX.Y
  RUN_ID="" REF=release-5.0 run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::REF must be a release branch in the form vX.Y or a version tag such as v5.0.0-rc.7, got 'release-5.0'"* ]]
}

@test "the release branch format is matched literally outside X and Y, regex characters included" {
  export ALLOW_DISPATCHED=true FLAKE_AUTOPILOT_RELEASE_BRANCH_FORMAT='release(X.Y)' FLAKE_AUTOPILOT_RELEASE_BRANCHES='release(0.38)'
  for ref in 'release(0.38)' v0.38.1-rc.1; do
    : > "$GITHUB_OUTPUT"
    RUN_JSON="$(release_run "$ref")"
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [ "$(get_output release-branch)" = "release(0.38)" ]
  done
  RUN_JSON="$(release_run 'releaseX0.38Y')"
  run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"ran on 'releaseX0.38Y', not 'main'"* ]]
  RUN_JSON="$(release_run 'release(0.38)')"
  RUNS_JSON='{"workflow_runs":[{"id":39697400024,"conclusion":"failure"}]}'
  RUN_ID="" REF='release(0.38)' run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  grep -q "runs?branch=release%280.38%29&status=completed" "$GH_CALLS"
}

