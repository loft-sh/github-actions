#!/usr/bin/env bats

SCRIPT="$BATS_TEST_DIRNAME/../src/check-qa-bot-pass.sh"
load gh_mock

setup() {
  setup_gh_mock
  export GITHUB_OUTPUT; GITHUB_OUTPUT="$(mktemp)"
  export GITHUB_REPOSITORY="owner/repo"
  export PR_NUMBER=42
  export PR_HEAD_SHA="tested-head-sha"
  export PR_BRANCH="backport/release-5.0/pr-1"
  export GH_MOCK_CALLS="$BATS_TEST_TMPDIR/calls"
}
teardown() { rm -f "$GITHUB_OUTPUT"; teardown_gh_mock; }

kv() { grep "^$1=" "$GITHUB_OUTPUT" | tail -n1; }

# qa_run <id> <external_id> [app-id]
qa_run() { printf '{"id":%s,"name":"qa-review","external_id":"%s","app":{"id":%s}}' "$1" "$2" "${3:-15368}"; }
runs() { local IFS=,; printf '{"check_runs":[%s]}' "$*"; }

@test "a head with the gate's bot pass proceeds" {
  GH_MOCK_CHECK_RUNS_JSON="$(runs "$(qa_run 5 qa-review-gate:bot)")" run "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv proceed)" = "proceed=true" ]
}

@test "a backport without the gate is left for a person" {
  run "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv proceed)" = "proceed=false" ]
  [[ "$output" == *"::warning::No qa-review check found for this head; add the qa-review gate to the repository."* ]]
}

@test "a qa-review run from another app is not the gate" {
  GH_MOCK_CHECK_RUNS_JSON="$(runs "$(qa_run 5 qa-review-gate:scope 99)")" run "$SCRIPT"
  [ "$(kv proceed)" = "proceed=false" ]
}

@test "a person's push that passed as out of scope is left for a person" {
  GH_MOCK_CHECK_RUNS_JSON="$(runs "$(qa_run 5 'qa-review-gate:scope^release-5.0')")" run "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv proceed)" = "proceed=false" ]
  [[ "$output" == *"::notice::PR #42: the QA review gate did not give head 'tested-head-sha' the bot pass"* ]]
}

@test "a person's push that got the backport pass is left for a person" {
  GH_MOCK_CHECK_RUNS_JSON="$(runs "$(qa_run 5 qa-review-gate:bot)" "$(qa_run 6 qa-review-gate:backport)")" run "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv proceed)" = "proceed=false" ]
}

@test "an override is left for a person, also after a bot pass" {
  GH_MOCK_CHECK_RUNS_JSON="$(runs "$(qa_run 5 qa-review-gate:bot)" "$(qa_run 6 qa-review-gate:override)")" run "$SCRIPT"
  [ "$(kv proceed)" = "proceed=false" ]
}

@test "a panel verdict, which has no external id, is left for a person" {
  GH_MOCK_CHECK_RUNS_JSON="$(runs "$(qa_run 5 '')")" run "$SCRIPT"
  [ "$(kv proceed)" = "proceed=false" ]
}

@test "a failed read does not approve" {
  GH_MOCK_CHECK_RUNS_FAIL=always run "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv proceed)" = "proceed=false" ]
  [[ "$output" == *"::warning::could not read the qa-review check of PR #42"* ]]
}

@test "a bot PR that is not a backport is not checked" {
  PR_BRANCH="renovate/go-deps" GH_MOCK_CHECK_RUNS_FAIL=always run "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(kv proceed)" = "proceed=true" ]
  [ ! -s "$GH_MOCK_CALLS" ]
}
