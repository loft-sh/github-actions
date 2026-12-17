#!/usr/bin/env bats
# Tests for generate-summary.sh

SCRIPT="$BATS_TEST_DIRNAME/../src/generate-summary.sh"
FIXTURES="$BATS_TEST_DIRNAME/fixtures"

setup() {
  MOCK_DIR=$(mktemp -d)
  export GITHUB_OUTPUT="$MOCK_DIR/output"
  touch "$GITHUB_OUTPUT"
}

teardown() {
  rm -rf "$MOCK_DIR"
}

# Helper: extract the failure-summary multiline value from GITHUB_OUTPUT
get_summary() {
  # Parse heredoc-style output: failure-summary<<EOF ... EOF
  sed -n '/^failure-summary<<EOF$/,/^EOF$/{ /^failure-summary<<EOF$/d; /^EOF$/d; p; }' "$GITHUB_OUTPUT"
}

# Helper: get single-line failure-summary value
get_summary_line() {
  grep '^failure-summary=' "$GITHUB_OUTPUT" | cut -d= -f2-
}

# --- All tests passed ---

@test "all-passed report shows success message" {
  REPORT_FILE="$FIXTURES/all-passed.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"All tests passed!"* ]]
  [[ "$summary" == *"5/5"* ]]
}

@test "all-passed report does not show Failed Tests section" {
  REPORT_FILE="$FIXTURES/all-passed.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" != *"Failed Tests"* ]]
}

@test "all-passed report shows correct duration" {
  REPORT_FILE="$FIXTURES/all-passed.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"Duration: 120s"* ]]
}

@test "all-passed report does not show skipped or pending lines" {
  REPORT_FILE="$FIXTURES/all-passed.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" != *"Skipped:"* ]]
  [[ "$summary" != *"Pending:"* ]]
}

# --- With failures ---

@test "failure report shows failed count" {
  REPORT_FILE="$FIXTURES/with-failures.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"Failed: 2"* ]]
  [[ "$summary" == *"Passed: 2"* ]]
}

@test "failure report lists failed tests with details" {
  REPORT_FILE="$FIXTURES/with-failures.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"[FAILED]"* ]]
  [[ "$summary" == *"syncs pods"* ]]
  [[ "$summary" == *"sync_test.go:20"* ]]
}

@test "panicked tests are counted as failures" {
  REPORT_FILE="$FIXTURES/with-failures.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"[PANICKED]"* ]]
  [[ "$summary" == *"handles network policies"* ]]
  [[ "$summary" == *"network_test.go:50"* ]]
}

@test "failure report shows skipped count" {
  REPORT_FILE="$FIXTURES/with-failures.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"Skipped: 1"* ]]
}

@test "failure report shows correct duration" {
  REPORT_FILE="$FIXTURES/with-failures.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"Duration: 180s"* ]]
}

@test "failure report shows Failed Tests section" {
  REPORT_FILE="$FIXTURES/with-failures.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"*Failed Tests:*"* ]]
}

# --- With pending ---

@test "pending report shows pending count" {
  REPORT_FILE="$FIXTURES/with-pending.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"Pending: 1"* ]]
}

@test "pending report shows skipped count" {
  REPORT_FILE="$FIXTURES/with-pending.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"Skipped: 1"* ]]
}

@test "pending report shows all passed when no failures" {
  REPORT_FILE="$FIXTURES/with-pending.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"All tests passed!"* ]]
}

# --- Suite with zero matched specs (SpecReports: null) ---

@test "a suite with null SpecReports does not abort the script" {
  REPORT_FILE="$FIXTURES/with-null-specreports.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]
}

@test "a suite with null SpecReports is excluded from counts of the other suite" {
  REPORT_FILE="$FIXTURES/with-null-specreports.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"Failed: 2"* ]]
  [[ "$summary" == *"Passed: 2"* ]]
  [[ "$summary" == *"Skipped: 1"* ]]
}

# --- Missing report file ---

@test "missing report file produces fallback message" {
  REPORT_FILE="$MOCK_DIR/nonexistent.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local line
  line="$(get_summary_line)"
  [[ "$line" == "No detailed failure summary available" ]]
}

@test "missing report file emits warning" {
  REPORT_FILE="$MOCK_DIR/nonexistent.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [[ "$output" == *"JSON report not found"* ]]
}

# --- Error handling ---

@test "fails when jq is not available" {
  local fake_bin
  fake_bin=$(mktemp -d)
  ln -s "$(command -v bash)" "$fake_bin/bash"
  ln -s "$(command -v ls)" "$fake_bin/ls"
  ln -s "$(command -v cat)" "$fake_bin/cat"
  ln -s "$(command -v echo)" "$fake_bin/echo"
  ln -s "$(command -v grep)" "$fake_bin/grep"
  ln -s "$(command -v sed)" "$fake_bin/sed"
  ln -s "$(command -v dirname)" "$fake_bin/dirname"
  ln -s "$(command -v test)" "$fake_bin/test"
  ln -s "$(command -v [)" "$fake_bin/["
  REPORT_FILE="$FIXTURES/all-passed.json" PATH="$fake_bin" run bash "$SCRIPT"
  [ "$status" -ne 0 ]
  [[ "$output" == *"jq is required"* ]]
  rm -rf "$fake_bin"
}

# --- Container hierarchy ---

@test "failure output includes container hierarchy" {
  REPORT_FILE="$FIXTURES/with-failures.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"VCluster Sync"* ]]
  [[ "$summary" == *"VCluster Networking"* ]]
}

# --- Emoji prefixes ---

@test "all-passed summary uses emoji prefixes" {
  REPORT_FILE="$FIXTURES/all-passed.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"📊 Selected:"* ]]
  [[ "$summary" == *"✅ All tests passed!"* ]]
  [[ "$summary" == *"⏱️ Duration:"* ]]
}

@test "failure summary uses emoji prefixes on counts" {
  REPORT_FILE="$FIXTURES/with-failures.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"📊 Selected:"* ]]
  [[ "$summary" == *"❌ Failed:"* ]]
  [[ "$summary" == *"✅ Passed:"* ]]
  [[ "$summary" == *"⏭️ Skipped:"* ]]
  [[ "$summary" == *"⏱️ Duration:"* ]]
}

@test "failed test lines are prefixed with ❌ and location with 📍" {
  REPORT_FILE="$FIXTURES/with-failures.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"❌ [FAILED]"* ]]
  [[ "$summary" == *"❌ [PANICKED]"* ]]
  [[ "$summary" == *"📍 "* ]]
}

@test "pending summary uses ⏸️ prefix" {
  REPORT_FILE="$FIXTURES/with-pending.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"⏸️ Pending:"* ]]
}

# --- Setup nodes ---

@test "setup nodes are not counted as passed tests" {
  # Ginkgo writes a passed report per SynchronizedBeforeSuite/AfterSuite process,
  # DeferCleanup and ReportAfterSuite. Only It nodes are tests.
  REPORT_FILE="$FIXTURES/with-setup-nodes.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"Selected: 3/3 tests"* ]]
  [[ "$summary" == *"All tests passed! (3/3)"* ]]
  [[ "$summary" != *"(9/3)"* ]]
}

@test "a failed setup node still counts as failed" {
  jq '(.[0].SpecReports[0].State) = "failed"' "$FIXTURES/with-setup-nodes.json" > "$MOCK_DIR/setup-failed.json"
  REPORT_FILE="$MOCK_DIR/setup-failed.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"Failed: 1"* ]]
  [[ "$summary" == *"Passed: 3"* ]]
  [[ "$summary" == *"[FAILED] [SynchronizedBeforeSuite]"* ]]
}

# --- Flaked specs (passed only on a retry) ---

@test "a spec that passed on a retry is reported as flaked" {
  # Ginkgo reports these as State "passed", so without their own line enabling
  # flake-attempts would silently erase the evidence the suite is degrading.
  REPORT_FILE="$FIXTURES/with-flakes.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"Flaked (passed on retry): 1"* ]]
  # Still counted as passed, matching ginkgo's own accounting - but the headline
  # is qualified rather than an unbroken "All tests passed!".
  [[ "$summary" == *"All tests passed (3/3), 1 only on a retry"* ]]
  [[ "$summary" != *"All tests passed!"* ]]
}

@test "a clean run reports no flaked line even with retries enabled" {
  # MaxFlakeAttempts > 1 alone is not a flake; NumAttempts must exceed 1 too.
  # The fixture must actually HAVE retries enabled, or the NumAttempts clause is
  # never exercised and could be deleted with this test still green.
  REPORT_FILE="$FIXTURES/with-retries-no-flakes.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  local summary
  summary="$(get_summary)"
  [[ "$summary" != *"Flaked"* ]]
  # Positive half: the summary was produced at all.
  [[ "$summary" == *"All tests passed! (2/2)"* ]]
}

@test "a report with no flake fields at all reports no flaked line" {
  # The other direction: MaxFlakeAttempts/NumAttempts absent entirely must not
  # trip the // 0 defaults into a false positive.
  REPORT_FILE="$FIXTURES/all-passed.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [[ "$(get_summary)" != *"Flaked"* ]]
  [[ "$(get_summary)" == *"All tests passed!"* ]]
}

# --- Long failure lists ---

# many_failures <n> — a report with n failed specs, named "spec 1" to "spec n".
many_failures() {
  jq -n --argjson n "$1" '[{
    PreRunStats: {TotalSpecs: $n, SpecsThatWillRun: $n}, RunTime: 0,
    SpecReports: [range(1; $n + 1) | {State: "failed", LeafNodeType: "It",
      LeafNodeText: ("spec " + tostring), LeafNodeLocation: {FileName: "a_test.go", LineNumber: .}}]
  }]' > "$MOCK_DIR/report.json"
}

@test "a long failure list names the first 8 and counts the rest" {
  many_failures 13
  REPORT_FILE="$MOCK_DIR/report.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"Failed: 13"* ]]
  [ "$(grep -c '^❌ \[FAILED\]' <<< "$summary")" -eq 8 ]
  [[ "$summary" == *"spec 8"$'\n'* ]]
  [[ "$summary" != *"spec 9"* ]]
  [[ "$summary" == *"…and 5 more failed tests. See the run for the full list."* ]]
}

@test "one failure past the limit is counted in the singular" {
  many_failures 9
  REPORT_FILE="$MOCK_DIR/report.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  [[ "$(get_summary)" == *"…and 1 more failed test. See the run for the full list."* ]]
}

@test "a failure list of exactly 8 is shown in full" {
  many_failures 8
  REPORT_FILE="$MOCK_DIR/report.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [ "$(grep -c '^❌ \[FAILED\]' <<< "$summary")" -eq 8 ]
  [[ "$summary" != *"more failed test"* ]]
}

# --- Selected specs that skipped themselves at run time ---

# self_skipped [split] - a report whose only selected spec skips itself in its BeforeAll,
# as the vcluster-pro real-nodes leg does without EC2 hosts (rerun 49442925576). With an
# argument, the first suite selects nothing and a second suite holds the spec.
self_skipped() {
  jq -n --arg split "${1:-}" '
    {State: "skipped", LeafNodeType: "It", LeafNodeText: "runs a Deployment and exposes it via a Service",
     ContainerHierarchyTexts: ["private-nodes-real-nodes-workload-vcluster", "workload readiness"],
     LeafNodeLocation: {FileName: "workload.go", LineNumber: 29},
     Failure: {Message: "real-nodes leg needs EC2 infra (EC2_* env from a cloud lane); skipping outside that lane\nsecond line", FailureNodeType: "BeforeAll"}} as $target
    | {State: "skipped", LeafNodeType: "It", LeafNodeText: "filtered out", LeafNodeLocation: {FileName: "other.go", LineNumber: 1}} as $filtered
    | {State: "passed", LeafNodeType: "SynchronizedBeforeSuite", LeafNodeText: "", LeafNodeLocation: {FileName: "suite_test.go", LineNumber: 1}} as $setup
    | if $split == "" then
        [{PreRunStats: {TotalSpecs: 757, SpecsThatWillRun: 1}, RunTime: 0, SpecReports: [$setup, $filtered, $target]}]
      else
        [{PreRunStats: {TotalSpecs: 5, SpecsThatWillRun: 0}, RunTime: 0, SpecReports: [$filtered]},
         {PreRunStats: {TotalSpecs: 757, SpecsThatWillRun: 1}, RunTime: 0, SpecReports: [$setup, $target]}]
      end' > "$MOCK_DIR/report.json"
}

@test "selected specs that all skipped themselves are not reported as all passed" {
  self_skipped
  REPORT_FILE="$MOCK_DIR/report.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"Nothing ran: the 1 selected spec skipped at run time"* ]]
  [[ "$summary" == *"Reason: real-nodes leg needs EC2 infra (EC2_* env from a cloud lane); skipping outside that lane"* ]]
  [[ "$summary" != *"second line"* ]]
  [[ "$summary" != *"All tests passed"* ]]
}

@test "selection spans suites" {
  self_skipped split
  REPORT_FILE="$MOCK_DIR/report.json" FOCUS_ACTIVE=true run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"The focus selected 1 spec and every one skipped itself at run time"* ]]
  [[ "$(get_summary)" == *"Selected: 1/762 tests"* ]]
  [[ "$(get_summary)" == *"Nothing ran: the 1 selected spec skipped at run time"* ]]
  [[ "$output" != *"matched no specs"* ]]
}

@test "selection and total counts add across suites for varied reports" {
  local first second selected summary
  for first in 0 2 7; do
    for second in 1 4; do
      for selected in 1 "$second"; do
        jq -n --argjson a "$first" --argjson b "$second" --argjson n "$selected" '
          [{PreRunStats: {TotalSpecs: $a, SpecsThatWillRun: 0}, SpecReports: null},
           {PreRunStats: {TotalSpecs: $b, SpecsThatWillRun: $n},
            SpecReports: [range(0; $n) | {State: "passed", LeafNodeType: "It"}]}]
        ' > "$MOCK_DIR/report.json"
        : > "$GITHUB_OUTPUT"
        REPORT_FILE="$MOCK_DIR/report.json" run bash "$SCRIPT"
        [ "$status" -eq 0 ]
        summary="$(get_summary)"
        [[ "$summary" == *"Selected: $selected/$((first + second)) tests"* ]]
        [[ "$summary" == *"All tests passed! ($selected/$selected)"* ]]
      done
    done
  done
}

@test "summary script can be invoked directly" {
  REPORT_FILE="$MOCK_DIR/nonexistent.json" run "$SCRIPT"
  [ "$status" -eq 0 ]
  [[ "$(get_summary_line)" == "No detailed failure summary available" ]]
}

@test "a skip without a message names no reason" {
  self_skipped
  jq '(.[0].SpecReports[2].Failure) = null' "$MOCK_DIR/report.json" > "$MOCK_DIR/no-reason.json"
  REPORT_FILE="$MOCK_DIR/no-reason.json" FOCUS_ACTIVE=true run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::The focus selected 1 spec and every one skipped itself at run time"* ]]
  [[ "$output" != *"at run time:"* ]]

  local summary
  summary="$(get_summary)"
  [[ "$summary" == *"Nothing ran: the 1 selected spec skipped at run time"* ]]
  [[ "$summary" != *"Reason:"* ]]
}

@test "a run with passed and skipped specs keeps the passed headline" {
  REPORT_FILE="$FIXTURES/with-pending.json" run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [[ "$(get_summary)" != *"Nothing ran"* ]]
  [[ "$(get_summary)" == *"All tests passed!"* ]]
}
