#!/usr/bin/env bats
# API-level tests for start.sh against a stubbed gh.
#
# The rule these pin down: a path that cannot confirm what it needs must refuse
# to open a check-run, rather than fall through and start work on a guess.

load gh_mock

SCRIPT="$BATS_TEST_DIRNAME/../src/start.sh"

setup() {
  setup_gh_mock
  export GITHUB_OUTPUT; GITHUB_OUTPUT="$(mktemp)"
  export INPUT_COMMAND="/test-e2e"
  export INPUT_PARSE_FOCUS="true"
  export INPUT_COMMENT_BODY="/test-e2e snapshots"
  export INPUT_COMMENT_AUTHOR="dev"
  export INPUT_AUTHOR_ASSOCIATION="MEMBER"
  export INPUT_PR_NUMBER="7"
  export INPUT_RUN_ATTEMPT="1"
  export INPUT_REPO="loft-sh/demo"
  export INPUT_CHECK_NAME_PREFIX="e2e"
  export INPUT_RUN_ID="999"
  export INPUT_SERVER_URL="https://github.com"
  export GH_TOKEN="x"
}

teardown() {
  rm -f "$GITHUB_OUTPUT"
  teardown_gh_mock
}

kv() { grep "^$1=" "$GITHUB_OUTPUT" | tail -n1 | cut -d= -f2-; }
created() { calls_matching "POST"; }

# --- happy path --------------------------------------------------------------

@test "defaults to the command used by the e2e caller" {
  unset INPUT_COMMAND
  export INPUT_COMMENT_BODY="/test-e2e snapshots"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv matched)" = "true" ]
  [ "$(kv should-run)" = "true" ]
  [ "$(kv check-run-id)" = "4242" ]
}

@test "opens a check-run and returns the identity the event does not carry" {
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv matched)" = "true" ]
  [ "$(kv should-run)" = "true" ]
  [ "$(kv head-sha)" = "abc123" ]
  [ "$(kv base-ref)" = "main" ]
  [ "$(kv is-fork)" = "false" ]
  [ "$(kv check-run-id)" = "4242" ]
  [ "$(kv reason)" = "" ]
}

@test "resolves a release-line base ref, not just the head sha" {
  export GH_MOCK_PR_JSON='{"head":{"sha":"deadbee","ref":"fix/thing","repo":{"full_name":"loft-sh/demo"}},"base":{"ref":"v0.29"},"state":"open"}'
  run bash "$SCRIPT"
  [ "$(kv base-ref)" = "v0.29" ]
  [ "$(kv head-sha)" = "deadbee" ]
}

# GitHub overrides details_url for check-runs owned by the github-actions app,
# so the summary carries the only link back to the logs that survives. Losing it
# leaves a check whose "View details" goes nowhere useful while the suite runs.
@test "the opened check-run links to the run from its summary" {
  run bash "$SCRIPT"
  [ "$(calls_matching 'View the run.*actions/runs/999')" -ge 1 ]
}

@test "no run id means no link rather than a broken one" {
  export INPUT_RUN_ID=""
  run bash "$SCRIPT"
  [ "$(calls_matching 'View the run')" -eq 0 ]
  [ "$(kv check-run-id)" = "4242" ]
}

# A caller that hands the work to a non-privileged run dispatches by branch, and
# `gh workflow run --ref` will not take a SHA.
@test "resolves the head branch as well as the head sha" {
  export GH_MOCK_PR_JSON='{"head":{"sha":"deadbee","ref":"fix/thing","repo":{"full_name":"loft-sh/demo"}},"base":{"ref":"v0.29"},"state":"open"}'
  run bash "$SCRIPT"
  [ "$(kv head-ref)" = "fix/thing" ]
}

@test "a payload with no head ref is treated as unreadable" {
  export GH_MOCK_PR_JSON='{"head":{"sha":"abc123","repo":{"full_name":"loft-sh/demo"}},"base":{"ref":"main"},"state":"open"}'
  run bash "$SCRIPT"
  [ "$(kv reason)" = "pull-request-unreadable" ]
  [ "$(created)" -eq 0 ]
}

@test "the whole happy path costs exactly two API calls" {
  run bash "$SCRIPT"
  [ "$(call_count)" -eq 2 ]
}

@test "emits a concurrency key the caller can interpolate safely" {
  export INPUT_COMMENT_BODY='/test-e2e containsAny {aws, azure}'
  run bash "$SCRIPT"
  key="$(kv concurrency-key)"
  [[ "$key" =~ ^pr-7-label-request-containsany-aws-azure-[0-9a-f]{8}$ ]]
}

@test "the emitted key distinguishes filters the slug alone would merge" {
  export INPUT_COMMENT_BODY='/test-e2e snapshots && aws'
  run bash "$SCRIPT"
  first="$(kv concurrency-key)"

  : > "$GITHUB_OUTPUT"
  export INPUT_COMMENT_BODY='/test-e2e snapshots || aws'
  run bash "$SCRIPT"
  [ "$first" != "$(kv concurrency-key)" ]
}

@test "the same request on different pull requests gets different keys" {
  run bash "$SCRIPT"
  first="$(kv concurrency-key)"

  : > "$GITHUB_OUTPUT"
  export INPUT_PR_NUMBER="8"
  run bash "$SCRIPT"
  [ "$first" != "$(kv concurrency-key)" ]
}

@test "repeating a request on the same pull request keeps its key" {
  run bash "$SCRIPT"
  first="$(kv concurrency-key)"

  : > "$GITHUB_OUTPUT"
  run bash "$SCRIPT"
  [ "$first" = "$(kv concurrency-key)" ]
}

@test "a focused request emits filter and focus separately" {
  export INPUT_COMMENT_BODY='/test-e2e snapshots --focus "creates snapshots"'
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv filter)" = "snapshots" ]
  [ "$(kv focus)" = "creates snapshots" ]
  [ "$(kv should-run)" = "true" ]
}

@test "focus syntax remains part of the filter unless parsing is enabled" {
  unset INPUT_PARSE_FOCUS
  export INPUT_COMMENT_BODY='/test-e2e snapshots --focus "creates snapshots"'
  run bash "$SCRIPT"
  [ "$(kv filter)" = 'snapshots --focus "creates snapshots"' ]
  [ "$(kv focus)" = "" ]
}

@test "focus is part of the check name and request summary" {
  export INPUT_COMMENT_BODY='/test-e2e snapshots --focus "creates snapshots"'
  run bash "$SCRIPT"
  [ "$(kv check-name)" = 'e2e: snapshots --focus "creates snapshots"' ]
  [ "$(calls_matching 'snapshots --focus "creates snapshots"')" -ge 1 ]
}

@test "the emitted key distinguishes focuses under the same label" {
  export INPUT_COMMENT_BODY='/test-e2e snapshots --focus "creates snapshots"'
  run bash "$SCRIPT"
  first="$(kv concurrency-key)"

  : > "$GITHUB_OUTPUT"
  export INPUT_COMMENT_BODY='/test-e2e snapshots --focus "deletes snapshots"'
  run bash "$SCRIPT"
  [ "$first" != "$(kv concurrency-key)" ]
}

@test "check identity distinguishes focus regexes that differ only by whitespace" {
  export INPUT_COMMENT_BODY='/test-e2e snapshots --focus "creates snapshots"'
  run bash "$SCRIPT"
  first_key="$(kv concurrency-key)"
  first_name="$(kv check-name)"

  : > "$GITHUB_OUTPUT"
  export INPUT_COMMENT_BODY='/test-e2e snapshots --focus "creates  snapshots"'
  run bash "$SCRIPT"
  [ "$first_key" != "$(kv concurrency-key)" ]
  [ "$first_name" != "$(kv check-name)" ]
}

@test "parentheses in focus are not validated as label syntax" {
  export INPUT_COMMENT_BODY='/test-e2e snapshots --focus "creates snapshots (HA)"'
  run bash "$SCRIPT"
  [ "$(kv reason)" = "" ]
  [ "$(kv should-run)" = "true" ]
}

@test "an explicit selected target opens the matching check" {
  export INPUT_ALLOWED_TARGETS="pro oss"
  export INPUT_TARGET_NAME="pro"
  export INPUT_COMMENT_BODY='/test-e2e private-nodes --target pro'
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv filter)" = "private-nodes" ]
  [ "$(kv target)" = "pro" ]
  [ "$(kv should-run)" = "true" ]
  [ "$(kv check-name)" = 'e2e: private-nodes --target pro' ]
  [ "$(created)" -eq 1 ]
}

@test "different targets get different concurrency keys" {
  export INPUT_ALLOWED_TARGETS="pro oss"
  export INPUT_TARGET_NAME="pro"
  export INPUT_COMMENT_BODY='/test-e2e private-nodes --target pro'
  run bash "$SCRIPT"
  pro_key="$(kv concurrency-key)"

  : > "$GITHUB_OUTPUT"
  export INPUT_TARGET_NAME="oss"
  export INPUT_COMMENT_BODY='/test-e2e private-nodes --target oss'
  run bash "$SCRIPT"
  [ "$pro_key" != "$(kv concurrency-key)" ]
}

@test "a target for another invocation stops before every API call" {
  export INPUT_ALLOWED_TARGETS="pro oss"
  export INPUT_TARGET_NAME="pro"
  export INPUT_COMMENT_BODY='/test-e2e coredns --target oss'
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv filter)" = "coredns" ]
  [ "$(kv target)" = "oss" ]
  [ "$(kv reason)" = "target-not-selected" ]
  [ "$(kv should-run)" = "false" ]
  [ "$(call_count)" -eq 0 ]
}

@test "a malformed target emits presentation-ready refusal details" {
  export INPUT_ALLOWED_TARGETS="pro oss"
  export INPUT_TARGET_NAME="pro"
  export INPUT_COMMENT_BODY='/test-e2e snapshots --target'
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv reason)" = "malformed-target" ]
  [ "$(kv reason-title)" = "Target option is not valid" ]
  [ "$(kv reason-guidance)" = 'Add one target before `--focus`. For example: `/test-e2e snapshots --target pro`.' ]
}

@test "an invalid target stops before every API call" {
  export INPUT_ALLOWED_TARGETS="pro oss"
  export INPUT_TARGET_NAME="pro"
  export INPUT_COMMENT_BODY='/test-e2e snapshots --target enterprise'
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv target)" = "enterprise" ]
  [ "$(kv reason)" = "invalid-target" ]
  [ "$(kv should-run)" = "false" ]
  [ "$(call_count)" -eq 0 ]
}

@test "an explicitly empty allowlist accepts no target" {
  export INPUT_ALLOWED_TARGETS=""
  export INPUT_TARGET_NAME="pro"
  export INPUT_COMMENT_BODY='/test-e2e snapshots --target pro'
  run bash "$SCRIPT"
  [ "$(kv reason)" = "invalid-target" ]
  [ "$(call_count)" -eq 0 ]
}

@test "an omitted target still selects the current invocation" {
  export INPUT_ALLOWED_TARGETS="pro oss"
  export INPUT_TARGET_NAME="pro"
  export INPUT_COMMENT_BODY='/test-e2e snapshots'
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv target)" = "" ]
  [ "$(kv should-run)" = "true" ]
  [ "$(created)" -eq 1 ]
}

@test "target and focus are both shown in the check request" {
  export INPUT_ALLOWED_TARGETS="pro oss"
  export INPUT_TARGET_NAME="oss"
  export INPUT_COMMENT_BODY='/test-e2e snapshots --target oss --focus "creates snapshots"'
  run bash "$SCRIPT"
  [ "$(kv filter)" = "snapshots" ]
  [ "$(kv target)" = "oss" ]
  [ "$(kv focus)" = "creates snapshots" ]
  [ "$(kv check-name)" = 'e2e: snapshots --target oss --focus "creates snapshots"' ]
  [ "$(calls_matching 'snapshots --target oss --focus "creates snapshots"')" -ge 1 ]
}

# --- --repeat and --runs ----------------------------------------------------

@test "default limits accept repeat 10 and runs 5 but refuse the next value" {
  unset INPUT_MAX_REPEAT INPUT_MAX_RUNS
  export INPUT_PARSE_REPEAT=true INPUT_PARSE_RUNS=true
  for option in repeat runs; do
    if [ "$option" = repeat ]; then limit=10; else limit=5; fi
    export INPUT_COMMENT_BODY="/test-e2e snapshots --$option $limit"
    : > "$GITHUB_OUTPUT"
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [ "$(kv should-run)" = true ]
    export INPUT_COMMENT_BODY="/test-e2e snapshots --$option $((limit + 1))"
    : > "$GITHUB_OUTPUT"
    run bash "$SCRIPT"
    [ "$(kv should-run)" = false ]
    [ "$(kv reason)" = "$option-out-of-range" ]
  done
}

@test "configured limits accept 3" {
  export INPUT_MAX_REPEAT=3 INPUT_MAX_RUNS=3 INPUT_PARSE_REPEAT=true INPUT_PARSE_RUNS=true
  for option in repeat runs; do
    export INPUT_COMMENT_BODY="/test-e2e snapshots --$option 3"
    : > "$GITHUB_OUTPUT"
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [ "$(kv should-run)" = true ]
    if [ "$option" = repeat ]; then
      [ "$(kv repeat)" = 3 ]
    else
      [ "$(kv runs | jq length)" -eq 3 ]
    fi
  done
}

@test "requests above configured limits do not reach GitHub" {
  export INPUT_MAX_REPEAT=3 INPUT_MAX_RUNS=3 INPUT_PARSE_REPEAT=true INPUT_PARSE_RUNS=true
  for option in repeat runs; do
    export INPUT_COMMENT_BODY="/test-e2e snapshots --$option 4"
    : > "$GITHUB_OUTPUT"
    run bash "$SCRIPT"
    [ "$(kv should-run)" = false ]
    [ "$(kv reason)" = "$option-out-of-range" ]
    [ "$(kv reason-guidance)" = 'Use a number from 1 to 3.' ]
    [ "$(call_count)" -eq 0 ]
  done
}

@test "invalid configured limits cannot create checks or dispatch work" {
  export INPUT_PARSE_REPEAT=true INPUT_PARSE_RUNS=true
  for input in INPUT_MAX_REPEAT INPUT_MAX_RUNS; do
    if [ "$input" = INPUT_MAX_REPEAT ]; then too_high=11; else too_high=6; fi
    for value in '' 0 -1 1.5 nope "$too_high"; do
      export INPUT_MAX_REPEAT=10 INPUT_MAX_RUNS=5
      export "$input=$value"
      : > "$GITHUB_OUTPUT"
      run bash "$SCRIPT"
      [ "$status" -ne 0 ]
      [ "$(kv should-run)" != true ]
      if [ "$input" = INPUT_MAX_REPEAT ]; then
        [[ "$output" == *max-repeat* && "$output" == *10* ]]
      else
        [[ "$output" == *max-runs* && "$output" == *5* ]]
      fi
      [ "$(call_count)" -eq 0 ]
    done
  done
}

@test "a plain command still emits its one run" {
  run bash "$SCRIPT"
  [ "$(kv runs)" = "$(jq -cn --arg key "$(kv concurrency-key)" '[{"check-run-id": 4242, "concurrency-key": $key, "check-name": "e2e: snapshots"}]')" ]
  [ "$(kv repeat)" = "" ]
  [ "$(kv timeout)" = "" ]
}

@test "--timeout minutes are returned and shown in the request summary" {
  export INPUT_PARSE_TIMEOUT="true"
  export INPUT_COMMENT_BODY="/test-e2e snapshots --timeout 120 --focus x"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv should-run)" = "true" ]
  [ "$(kv filter)" = "snapshots" ]
  [ "$(kv focus)" = "x" ]
  [ "$(kv timeout)" = "120" ]
  [ "$(kv check-name)" = 'e2e: snapshots --focus "x"' ]
  [ "$(calls_matching '--timeout 120')" -ge 1 ]
}

@test "--timeout stays part of the filter unless parsing is enabled" {
  export INPUT_COMMENT_BODY="/test-e2e snapshots --timeout 120"
  run bash "$SCRIPT"
  [ "$(kv filter)" = "snapshots --timeout 120" ]
  [ "$(kv timeout)" = "" ]
}

@test "an out-of-range timeout is refused before any API call" {
  export INPUT_PARSE_TIMEOUT="true"
  export INPUT_COMMENT_BODY="/test-e2e snapshots --timeout 151"
  run bash "$SCRIPT"
  [ "$(kv should-run)" = "false" ]
  [ "$(kv reason)" = "timeout-out-of-range" ]
  [ "$(call_count)" -eq 0 ]
}

@test "--runs opens one check per run, each with its own key" {
  export INPUT_PARSE_RUNS="true"
  export INPUT_COMMENT_BODY="/test-e2e snapshots --runs 3"
  run bash "$SCRIPT"
  [ "$(kv should-run)" = "true" ]
  [ "$(kv filter)" = "snapshots" ]
  [ "$(created)" -eq 3 ]
  [ "$(kv runs | jq -r '[.[]["check-name"]] | join("|")')" = "e2e: snapshots (run 1/3)|e2e: snapshots (run 2/3)|e2e: snapshots (run 3/3)" ]
  [ "$(kv runs | jq '[.[]["concurrency-key"]] | unique | length')" -eq 3 ]
  [ "$(kv runs | jq -r '.[1]["concurrency-key"]')" = "$(kv runs | jq -r '.[0]["concurrency-key"]' | sed 's/-run-1-of-3$//')-run-2-of-3" ]
  [ "$(kv check-name)" = "e2e: snapshots (run 1/3)" ]
  [ "$(calls_matching 'with `/test-e2e snapshots --runs 3`')" -eq 3 ]
}

@test "--repeat opens one check whose key differs from the plain request" {
  run bash "$SCRIPT"
  plain_key="$(kv concurrency-key)"
  : > "$GITHUB_OUTPUT"
  export INPUT_PARSE_REPEAT="true"
  export INPUT_COMMENT_BODY='/test-e2e snapshots --repeat 4 --focus "x"'
  run bash "$SCRIPT"
  [ "$(kv should-run)" = "true" ]
  [ "$(kv repeat)" = "4" ]
  [ "$(kv focus)" = "x" ]
  [ "$(kv check-name)" = 'e2e: snapshots --focus "x" (repeat 4)' ]
  [ "$(kv concurrency-key)" != "$plain_key" ]
  [ "$(kv concurrency-key)" = "$(kv runs | jq -r '.[0]["concurrency-key"]')" ]
}

@test "a run whose check cannot be opened closes the checks already opened" {
  export INPUT_PARSE_RUNS="true"
  export INPUT_COMMENT_BODY="/test-e2e snapshots --runs 3"
  export GH_MOCK_CREATE_FAIL_FROM=3
  run bash "$SCRIPT"
  [ "$(kv should-run)" = "false" ]
  [ "$(kv reason)" = "check-run-not-created" ]
  [ "$(kv runs)" = "[]" ]
  [ "$(kv check-run-id)" = "" ]
  [ "$(calls_matching 'PATCH.*conclusion=failure')" -eq 2 ]
}

@test "an out-of-range count is refused before any API call" {
  export INPUT_PARSE_RUNS="true"
  export INPUT_COMMENT_BODY="/test-e2e snapshots --runs 6"
  run bash "$SCRIPT"
  [ "$(kv should-run)" = "false" ]
  [ "$(kv reason)" = "runs-out-of-range" ]
  [ "$(kv reason-title)" = '`--runs` is out of range' ]
  [ "$(call_count)" -eq 0 ]
}

@test "--runs stays part of the filter unless parsing is enabled" {
  export INPUT_COMMENT_BODY="/test-e2e snapshots --runs 3"
  run bash "$SCRIPT"
  [ "$(kv filter)" = "snapshots --runs 3" ]
  [ "$(created)" -eq 1 ]
}

# --- authorization -----------------------------------------------------------

@test "a past contributor cannot run it, and no API call is made" {
  export INPUT_AUTHOR_ASSOCIATION="CONTRIBUTOR"
  run bash "$SCRIPT"
  [ "$(kv reason)" = "insufficient-permission" ]
  [ "$(kv should-run)" = "false" ]
  [ "$(call_count)" -eq 0 ]
}

@test "a missing association is refused rather than defaulted to allowed" {
  export INPUT_AUTHOR_ASSOCIATION=""
  run bash "$SCRIPT"
  [ "$(kv reason)" = "insufficient-permission" ]
  [ "$(call_count)" -eq 0 ]
}

@test "a fork pull request is refused and nothing is created" {
  export GH_MOCK_PR_JSON='{"head":{"sha":"abc123","ref":"feature/x","repo":{"full_name":"someone/demo"}},"base":{"ref":"main"},"state":"open"}'
  run bash "$SCRIPT"
  [ "$(kv reason)" = "fork" ]
  [ "$(kv is-fork)" = "true" ]
  [ "$(kv should-run)" = "false" ]
  [ "$(calls_matching '/collaborators/')" -eq 0 ]
  [ "$(created)" -eq 0 ]
}

@test "an opted-in fork opens a check for a writer" {
  export INPUT_ALLOW_FORKS="true"
  export GH_MOCK_PR_JSON='{"head":{"sha":"fork123","ref":"feature/x","repo":{"full_name":"someone/demo"}},"base":{"ref":"main"},"state":"open"}'
  export GH_MOCK_PERMISSION_JSON='{"permission":"write"}'
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv is-fork)" = "true" ]
  [ "$(kv head-sha)" = "fork123" ]
  [ "$(kv should-run)" = "true" ]
  [ "$(kv reason)" = "" ]
  [ "$(calls_matching '/collaborators/dev/permission')" -eq 1 ]
  [ "$(created)" -eq 1 ]
}

@test "an opted-in fork refuses a re-run before any permission lookup or check" {
  export INPUT_ALLOW_FORKS="true"
  export INPUT_RUN_ATTEMPT="2"
  export GH_MOCK_PR_JSON='{"head":{"sha":"fork123","ref":"feature/x","repo":{"full_name":"someone/demo"}},"base":{"ref":"main"},"state":"open"}'
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv is-fork)" = "true" ]
  [ "$(kv reason)" = "rerun-not-allowed" ]
  [ "$(kv should-run)" = "false" ]
  [ -z "$(kv check-run-id)" ]
  [ "$(calls_matching '/collaborators/dev/permission')" -eq 0 ]
  [ "$(calls_matching 'check-runs')" -eq 0 ]
}

@test "a same-repository re-run still runs" {
  export INPUT_ALLOW_FORKS="true"
  export INPUT_RUN_ATTEMPT="2"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv is-fork)" = "false" ]
  [ "$(kv should-run)" = "true" ]
}

@test "an opted-in fork refuses a read-only commenter" {
  export INPUT_ALLOW_FORKS="true"
  export GH_MOCK_PR_JSON='{"head":{"sha":"fork123","ref":"feature/x","repo":{"full_name":"someone/demo"}},"base":{"ref":"main"},"state":"open"}'
  export GH_MOCK_PERMISSION_JSON='{"permission":"read"}'
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv is-fork)" = "true" ]
  [ "$(kv reason)" = "insufficient-permission" ]
  [ "$(kv should-run)" = "false" ]
  [ "$(created)" -eq 0 ]
}

@test "an opted-in fork fails closed when permission cannot be read" {
  export INPUT_ALLOW_FORKS="true"
  export GH_MOCK_PR_JSON='{"head":{"sha":"fork123","ref":"feature/x","repo":{"full_name":"someone/demo"}},"base":{"ref":"main"},"state":"open"}'
  export GH_MOCK_PERMISSION_FAIL=1
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv is-fork)" = "true" ]
  [ "$(kv reason)" = "permission-unreadable" ]
  [ "$(kv should-run)" = "false" ]
  [ "$(created)" -eq 0 ]
}

@test "an opted-in fork fails closed on a malformed permission response" {
  export INPUT_ALLOW_FORKS="true"
  export GH_MOCK_PR_JSON='{"head":{"sha":"fork123","ref":"feature/x","repo":{"full_name":"someone/demo"}},"base":{"ref":"main"},"state":"open"}'
  export GH_MOCK_PERMISSION_JSON='{}'
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv reason)" = "permission-unreadable" ]
  [ "$(kv should-run)" = "false" ]
  [ "$(created)" -eq 0 ]
}

@test "a closed pull request is refused" {
  export GH_MOCK_PR_JSON='{"head":{"sha":"abc123","ref":"feature/x","repo":{"full_name":"loft-sh/demo"}},"base":{"ref":"main"},"state":"closed"}'
  run bash "$SCRIPT"
  [ "$(kv reason)" = "pull-request-closed" ]
  [ "$(created)" -eq 0 ]
}

# --- API failures must not fall through -------------------------------------

@test "an unreadable pull request stops rather than guessing" {
  export GH_MOCK_PR_FAIL=1
  run bash "$SCRIPT"
  [ "$(kv reason)" = "pull-request-unreadable" ]
  [ "$(created)" -eq 0 ]
}

@test "a pull request payload missing the base ref is treated as unreadable" {
  export GH_MOCK_PR_JSON='{"head":{"sha":"abc123","ref":"feature/x","repo":{"full_name":"loft-sh/demo"}},"state":"open"}'
  run bash "$SCRIPT"
  [ "$(kv reason)" = "pull-request-unreadable" ]
  [ "$(created)" -eq 0 ]
}

@test "a failed create is reported, not returned as success" {
  export GH_MOCK_CREATE_FAIL=1
  run bash "$SCRIPT"
  [ "$(kv reason)" = "check-run-not-created" ]
  [ "$(kv check-run-id)" = "" ]
  [ "$(kv should-run)" = "false" ]
}

# A 200 with no id leaves a check-run on the commit that nothing can ever close.
@test "a create returning no id is reported, not returned as success" {
  export GH_MOCK_CREATE_JSON='{}'
  run bash "$SCRIPT"
  [ "$(kv reason)" = "check-run-not-created" ]
  [ "$(kv check-run-id)" = "" ]
  [ "$(kv should-run)" = "false" ]
}

# The create may have happened even when its response cannot be decoded. The
# id is unrecoverable here, but callers must still receive the declared refusal
# outputs instead of an abrupt jq exit with every output undefined.
@test "a malformed create response is reported with defined outputs" {
  export GH_MOCK_CREATE_JSON='not json at all'
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv reason)" = "check-run-not-created" ]
  [ "$(kv check-run-id)" = "" ]
  [ "$(kv should-run)" = "false" ]
}

@test "a create response with a non-numeric id is not accepted" {
  export GH_MOCK_CREATE_JSON='{"id":{"unexpected":true}}'
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv reason)" = "check-run-not-created" ]
  [ "$(kv check-run-id)" = "" ]
  [ "$(kv should-run)" = "false" ]
}

# --- quiet paths -------------------------------------------------------------

@test "an ordinary comment touches no API at all" {
  export INPUT_COMMENT_BODY="LGTM"
  run bash "$SCRIPT"
  [ "$(kv matched)" = "false" ]
  [ "$(call_count)" -eq 0 ]
}

@test "an empty filter is reported before any API call" {
  export INPUT_COMMENT_BODY="/test-e2e"
  run bash "$SCRIPT"
  [ "$(kv reason)" = "empty-filter" ]
  [ "$(call_count)" -eq 0 ]
}

@test "an empty focus is reported before any API call" {
  export INPUT_COMMENT_BODY='/test-e2e snapshots --focus ""'
  run bash "$SCRIPT"
  [ "$(kv reason)" = "malformed-focus" ]
  [ "$(call_count)" -eq 0 ]
}

@test "a filter that would escape the caller's guards opens no check-run" {
  export INPUT_COMMENT_BODY="/test-e2e snapshots) || non-default || (snapshots"
  run bash "$SCRIPT"
  [ "$(kv reason)" = "malformed-filter" ]
  [ "$(kv should-run)" = "false" ]
  [ "$(kv matched)" = "true" ]
  [ "$(call_count)" -eq 0 ]
}

# checker "<exit per call>" <stdout> — a stand-in for the Go label filter checker.
# Call n exits with the nth code; CHECKER_CALLS records each filter it got.
checker() {
  export INPUT_LABELFILTER_BIN="$BATS_TEST_TMPDIR/labelfilter"
  export CHECKER_EXITS="$1" CHECKER_OUT="$2" CHECKER_CALLS="$BATS_TEST_TMPDIR/checker-calls"
  cat > "$INPUT_LABELFILTER_BIN" <<'STUB'
#!/usr/bin/env bash
read -ra exits <<< "$CHECKER_EXITS"
n=0; [[ -f "$CHECKER_CALLS" ]] && n=$(wc -l < "$CHECKER_CALLS")
printf '%s\n' "$1" >> "$CHECKER_CALLS"
printf '%s' "$CHECKER_OUT"
exit "${exits[n]:-0}"
STUB
  chmod +x "$INPUT_LABELFILTER_BIN"
}

@test "a filter Ginkgo cannot parse is refused before any API call" {
  export INPUT_COMMENT_BODY='/test-e2e "managementv1: audit"'
  checker "3" "Invalid set operation 'audit\"'."
  run bash "$SCRIPT"
  [ "$(kv reason)" = "malformed-filter" ]
  [ "$(kv should-run)" = "false" ]
  [ "$(kv matched)" = "true" ]
  [[ "$(kv reason-guidance)" == "Ginkgo cannot parse the filter. The run log has Ginkgo's reason."* ]]
  [[ "$output" == *"Invalid set operation 'audit\"'."* ]]
  [ "$(call_count)" -eq 0 ]
}

@test "a filter that parses bare but not wrapped is refused with the regex hint" {
  export INPUT_COMMENT_BODY='/test-e2e sync || /snapshots'
  checker "0 3" "Mismatched '(' - could not find matching ')'."
  run bash "$SCRIPT"
  [ "$(cat "$CHECKER_CALLS")" = $'sync || /snapshots\n(sync || /snapshots)' ]
  [ "$(kv reason)" = "malformed-filter" ]
  [[ "$(kv reason-guidance)" == "The filter does not parse inside parentheses"* ]]
  [ "$(call_count)" -eq 0 ]
}

@test "a filter Ginkgo accepts in both forms goes on to open a check-run" {
  export INPUT_COMMENT_BODY='/test-e2e managementv1: containsAny audit'
  checker "0 0" ""
  run bash "$SCRIPT"
  [ "$(cat "$CHECKER_CALLS")" = $'managementv1: containsAny audit\n(managementv1: containsAny audit)' ]
  [ "$(kv reason)" != "malformed-filter" ]
  [ "$(kv filter)" = "managementv1: containsAny audit" ]
  [ "$(call_count)" -gt 0 ]
}

@test "a checker that cannot start does not refuse a valid filter" {
  export INPUT_COMMENT_BODY='/test-e2e snapshots'
  checker "1 1" "This program can only be run on AMD64 processors with v4 microarchitecture support."
  run bash "$SCRIPT"
  [ "$(kv reason)" != "malformed-filter" ]
  [ "$(call_count)" -gt 0 ]
}

@test "a comment outside a pull request is reported before any API call" {
  export INPUT_PR_NUMBER=""
  run bash "$SCRIPT"
  [ "$(kv reason)" = "not-a-pull-request" ]
  [ "$(call_count)" -eq 0 ]
}

# --- GitHub App identity -----------------------------------------------------

app_finish_workflow() {
  printf '%s\n' 'jobs:' '  finish:' '    steps:' \
    '      - uses: loft-sh/github-actions/.github/actions/comment-triggered-check@comment-triggered-check/v1' \
    '        with:' '          mode: finish' '          app-client-id: i' '          app-private-key: k'
}

@test "the app opens the check when the dispatched workflow finishes with it" {
  export INPUT_APP_TOKEN="app"
  GH_MOCK_WORKFLOW="$(app_finish_workflow)"; export GH_MOCK_WORKFLOW
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv check-run-id)" = "4242" ]
  [ "$(tokens_for "POST")" = "app" ]
  [ "$(tokens_for "/pulls/")" = "x" ]
  [ "$(tokens_for "/contents/")" = "x" ]
  [ "$(calls_matching "contents/.github/workflows/e2e-ginkgo.yaml.*ref=feature/x")" -eq 1 ]
}

@test "a workflow that finishes without the app keeps the job token" {
  export INPUT_APP_TOKEN="app"
  export GH_MOCK_WORKFLOW=$'jobs:\n  finish:\n    steps:\n      - uses: x/comment-triggered-check@v1\n        with:\n          mode: finish\n'
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv should-run)" = "true" ]
  [ "$(tokens_for "POST")" = "x" ]
}

@test "a fork is checked against the target branch's workflow" {
  export INPUT_APP_TOKEN="app"
  export INPUT_ALLOW_FORKS="true"
  export INPUT_FINISH_WORKFLOW="e2e.yaml"
  export GH_MOCK_PR_JSON='{"head":{"sha":"abc123","ref":"feature/x","repo":{"full_name":"someone/demo"}},"base":{"ref":"release-1"},"state":"open"}'
  GH_MOCK_WORKFLOW="$(app_finish_workflow)"; export GH_MOCK_WORKFLOW
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(calls_matching "contents/.github/workflows/e2e.yaml.*ref=release-1")" -eq 1 ]
  [ "$(tokens_for "/permission")" = "x" ]
  [ "$(tokens_for "POST")" = "app" ]
}

@test "an unreadable workflow keeps the job token and still runs" {
  export INPUT_APP_TOKEN="app"
  export GH_MOCK_CONTENTS_FAIL=1
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv should-run)" = "true" ]
  [ "$(tokens_for "POST")" = "x" ]
}

@test "without an app token nothing extra is read and the job token opens the check" {
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(calls_matching "/contents/")" -eq 0 ]
  [ "$(tokens_for "POST")" = "x" ]
}

# --- the reply ---------------------------------------------------------------

reply_on() {
  export INPUT_REPLY="true" INPUT_COMMENT_ID="777" INPUT_RUN_LABEL="Pro"
  export INPUT_REPLY_JITTER_SECONDS="0" GH_MOCK_CREATE_SEQ=1
}
reply_body() { cat "$MOCK_DIR/comment-9001"; }
ext_of() { jq -c '.external_id | fromjson' "$MOCK_DIR/checkrun-$1.json"; }
EXISTING='[{"id":9001,"user":{"type":"Bot"},"body":"<!-- comment-triggered-check:reply:777 -->"}]'

@test "without reply the command posts and reacts to nothing" {
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(calls_matching "comments")" -eq 0 ]
  [ "$(calls_matching "reactions")" -eq 0 ]
  [ "$(calls_matching "external_id")" -eq 0 ]
}

@test "reply reacts, posts one reply, and stamps it on the check" {
  reply_on
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv should-run)" = "true" ]
  [ "$(calls_matching "POST repos/loft-sh/demo/issues/comments/777/reactions -f content=eyes")" -eq 1 ]
  [ "$(calls_matching "POST repos/loft-sh/demo/issues/7/comments")" -eq 1 ]
  [ "$(ext_of 5001)" = '{"r":9001,"a":1,"l":"Pro"}' ]
  [ "$(head -n1 <<< "$(reply_body)")" = "<!-- comment-triggered-check:reply:777 -->" ]
  [[ "$(reply_body)" == *':rocket: `/test-e2e snapshots` started 1 run on `abc123`.'* ]]
  [[ "$(reply_body)" == *"- Pro: starting, [view the check](https://github.com/loft-sh/demo/runs/5001)"* ]]
}

@test "the first version of the reply never announces a failure" {
  reply_on
  run bash "$SCRIPT"
  first="$(grep -m1 "POST repos/loft-sh/demo/issues/7/comments" "$GH_MOCK_CALLS")"
  [[ "$first" == *':rocket: `/test-e2e snapshots` is starting on `abc123`.'* ]]
  [[ "$first" != *":x:"* ]]
}

@test "reply labels every run of --runs" {
  reply_on
  export INPUT_PARSE_RUNS="true" INPUT_COMMENT_BODY="/test-e2e snapshots --runs 3"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(for id in 5001 5002 5003; do ext_of "$id" | jq -r .l; done | paste -sd, -)" = "Pro, run 1 of 3,Pro, run 2 of 3,Pro, run 3 of 3" ]
  [[ "$(reply_body)" == *"started 3 runs"*"- Pro, run 3 of 3: starting,"* ]]
}

@test "the label defaults to the check name prefix" {
  reply_on
  unset INPUT_RUN_LABEL
  run bash "$SCRIPT"
  [ "$(ext_of 5001 | jq -r .l)" = "e2e" ]
}

@test "a second invocation in the same run adds its rows to the same reply" {
  reply_on
  run bash "$SCRIPT"
  export GH_MOCK_COMMENTS_JSON="$EXISTING" INPUT_RUN_LABEL="OSS"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(calls_matching "POST repos/loft-sh/demo/issues/7/comments")" -eq 1 ]
  [[ "$(reply_body)" == *"started 2 runs"*"- Pro: starting,"*"- OSS: starting,"* ]]
}

@test "a re-run of the workflow shows only its own checks in the same reply" {
  reply_on
  run bash "$SCRIPT"
  export GH_MOCK_COMMENTS_JSON="$EXISTING" INPUT_RUN_ATTEMPT="2"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(calls_matching "POST repos/loft-sh/demo/issues/7/comments")" -eq 1 ]
  [ "$(ext_of 5002)" = '{"r":9001,"a":2,"l":"Pro"}' ]
  [[ "$(reply_body)" == *"started 1 run"*"runs/5002"* ]]
  [[ "$(reply_body)" != *"runs/5001"* ]]
}

@test "a reply that cannot be posted still runs the command" {
  reply_on
  export GH_MOCK_COMMENT_CREATE_FAIL=1
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv should-run)" = "true" ]
  [[ "$output" == *"could not post the reply"* ]]
  [ "$(calls_matching "external_id")" -eq 0 ]
}

@test "comments that cannot be listed skip the reply and still run the command" {
  reply_on
  export GH_MOCK_COMMENTS_FAIL=1
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv should-run)" = "true" ]
  [ "$(calls_matching "POST repos/loft-sh/demo/issues/7/comments")" -eq 0 ]
}

@test "a reply with no check behind it is removed" {
  reply_on
  export GH_MOCK_CREATE_FAIL=1
  run bash "$SCRIPT"
  [ "$(kv reason)" = "check-run-not-created" ]
  [ "$(calls_matching "DELETE repos/loft-sh/demo/issues/comments/9001")" -eq 1 ]
}

@test "a refused command posts no reply" {
  reply_on
  export INPUT_AUTHOR_ASSOCIATION="NONE"
  run bash "$SCRIPT"
  [ "$(kv reason)" = "insufficient-permission" ]
  [ "$(calls_matching "comments")" -eq 0 ]
}

@test "reply without a comment id does nothing extra" {
  reply_on
  export INPUT_COMMENT_ID=""
  run bash "$SCRIPT"
  [ "$(kv should-run)" = "true" ]
  [ "$(calls_matching "comments")" -eq 0 ]
}

@test "a person's comment carrying the reply marker is not taken as the reply" {
  reply_on
  printf '<!-- comment-triggered-check:reply:777 -->\nplanted' > "$MOCK_DIR/comment-6000"
  export GH_MOCK_COMMENTS_JSON='[{"id":6000,"user":{"type":"User"},"body":"<!-- comment-triggered-check:reply:777 -->\nplanted"}]'
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(calls_matching "POST repos/loft-sh/demo/issues/7/comments")" -eq 1 ]
  [ "$(ext_of 5001 | jq -r .r)" = "9001" ]
  [ "$(calls_matching "issues/comments/6000")" -eq 0 ]
  [ "$(cat "$MOCK_DIR/comment-6000")" = $'<!-- comment-triggered-check:reply:777 -->\nplanted' ]
}
