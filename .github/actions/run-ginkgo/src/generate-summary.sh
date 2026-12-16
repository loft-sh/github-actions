#!/usr/bin/env bash
set -euo pipefail

# Required env vars: GITHUB_OUTPUT
# Optional env vars: REPORT_FILE (defaults to test-reports/report.json),
# FOCUS_ACTIVE, EMPTY_SELECTION_CONCLUSION

REPORT_FILE="${REPORT_FILE:-test-reports/report.json}"

# Most failed tests the summary names. Every caller posts it to Slack through
# ci-test-notify, which cuts a message at 3000 characters, and a failed test
# takes up to ~265 of them; 8 keeps the "more" line visible. It also keeps the
# summary far below Linux's 128 KiB limit on one env var.
MAX_LISTED_FAILURES=8

if [[ ! -f "$REPORT_FILE" ]]; then
  echo "::warning::JSON report not found at ${REPORT_FILE}"
  if [[ -d "$(dirname "$REPORT_FILE")" ]]; then
    echo "Directory contents:"
    ls -lah "$(dirname "$REPORT_FILE")" || true
  else
    echo "Report directory does not exist"
  fi
  echo "failure-summary=No detailed failure summary available" >> "$GITHUB_OUTPUT"
  exit 0
fi

echo "Generating failure summary from JSON report..."

command -v jq >/dev/null || { echo "::error::jq is required but not found"; exit 1; }

# Count as failed: anything not passed, skipped, or pending. Suites matching zero specs
# under the label filter (e.g. a discovered package with no matching labels) report
# "SpecReports": null rather than [] - default to [] so they don't abort the whole script.
# Passed is restricted to It nodes: ginkgo also writes one passed report per setup node
# (SynchronizedBeforeSuite per process, AfterSuite, DeferCleanup, ReportAfterSuite), and
# counting those printed headlines such as "All tests passed! (29/3)". Failed stays
# unrestricted on purpose - a setup node that fails must still redden the summary.
STATS=$(jq -r '
  {
    failed: ([.[] | (.SpecReports // [])[] | select(.State | IN("passed", "skipped", "pending") | not)] | length),
    passed: ([.[] | (.SpecReports // [])[] | select(.LeafNodeType == "It" and .State == "passed")] | length),
    # Specs that only passed on a retry. Ginkgo reports these as State "passed",
    # so without their own count they are indistinguishable from a clean pass and
    # enabling flake-attempts would silently erase the evidence that the suite is
    # degrading - on a release bump PR, exactly the signal worth keeping.
    # Same predicate ginkgo uses for CountOfFlakedSpecs.
    flaked: ([.[] | (.SpecReports // [])[] | select(.LeafNodeType == "It" and .State == "passed" and (.MaxFlakeAttempts // 0) > 1 and (.NumAttempts // 0) > 1)] | length),
    skipped: ([.[] | (.SpecReports // [])[] | select(.State == "skipped")] | length),
    pending: ([.[] | (.SpecReports // [])[] | select(.State == "pending")] | length),
    total_specs: (.[0].PreRunStats.TotalSpecs // 0),
    specs_to_run: (.[0].PreRunStats.SpecsThatWillRun // 0),
    # Summed over every suite, not only the first: a focus can select specs in a later suite only.
    selected: ([.[] | .PreRunStats.SpecsThatWillRun // 0] | add // 0),
    runtime: ((.[0].RunTime // 0) / 1000000000 | floor)
  }
' "$REPORT_FILE")

FAILED_COUNT=$(echo "$STATS" | jq -r '.failed')
PASSED_COUNT=$(echo "$STATS" | jq -r '.passed')
SKIPPED_COUNT=$(echo "$STATS" | jq -r '.skipped')
PENDING_COUNT=$(echo "$STATS" | jq -r '.pending')
FLAKED_COUNT=$(echo "$STATS" | jq -r '.flaked')
TOTAL_SPECS=$(echo "$STATS" | jq -r '.total_specs')
SPECS_TO_RUN=$(echo "$STATS" | jq -r '.specs_to_run')
RUNTIME=$(echo "$STATS" | jq -r '.runtime')
SELECTED_COUNT=$(echo "$STATS" | jq -r '.selected')

# What the selected specs said when they skipped themselves at run time (Skip() in a
# BeforeAll or the spec body). A spec the filters left out is skipped with no message.
# First line of each distinct message, so the annotation and the summary stay one line.
SKIP_REASON=$(jq -r '
  [.[] | (.SpecReports // [])[]
    | select(.LeafNodeType == "It" and .State == "skipped")
    | ((.Failure.Message // "") + "\n" | split("\n")[0] | gsub("\r"; "") | gsub("^\\s+|\\s+$"; ""))
    | select(. != "")]
  | unique | join("; ") | .[0:300]
' "$REPORT_FILE")
SPEC_NOUN="specs"; [[ "$SELECTED_COUNT" -eq 1 ]] && SPEC_NOUN="spec"

{
  echo "failure-summary<<EOF"

  echo "*Test Results Summary:*"
  echo "📊 Executed: ${SPECS_TO_RUN}/${TOTAL_SPECS} tests"

  if [[ "$FAILED_COUNT" -gt 0 ]]; then
    echo "❌ Failed: ${FAILED_COUNT}"
    echo "✅ Passed: ${PASSED_COUNT}"
  elif [[ "$PASSED_COUNT" -eq 0 && "$SELECTED_COUNT" -gt 0 ]]; then
    # Selected, then skipped at run time: nothing was tested, so not "All tests passed!".
    echo "⏭️ Nothing ran: the ${SELECTED_COUNT} selected ${SPEC_NOUN} skipped at run time"
    if [[ -n "$SKIP_REASON" ]]; then
      echo "   Reason: ${SKIP_REASON}"
    fi
  else
    if [[ "$FLAKED_COUNT" -gt 0 ]]; then
      # Not "All tests passed!" unqualified - some only passed on a retry, and
      # saying so here is the whole point of tracking them.
      echo "✅ All tests passed (${PASSED_COUNT}/${SPECS_TO_RUN}), ${FLAKED_COUNT} only on a retry"
    else
      echo "✅ All tests passed! (${PASSED_COUNT}/${SPECS_TO_RUN})"
    fi
  fi

  if [[ "$SKIPPED_COUNT" -gt 0 ]]; then
    echo "⏭️ Skipped: ${SKIPPED_COUNT}"
  fi
  if [[ "$PENDING_COUNT" -gt 0 ]]; then
    echo "⏸️ Pending: ${PENDING_COUNT}"
  fi
  if [[ "$FLAKED_COUNT" -gt 0 ]]; then
    echo "🔁 Flaked (passed on retry): ${FLAKED_COUNT}"
  fi
  echo "⏱️ Duration: ${RUNTIME}s"

  if [[ "$FAILED_COUNT" -gt 0 ]]; then
    echo ""
    echo "*Failed Tests:*"
    jq -r --argjson max "$MAX_LISTED_FAILURES" '[.[] | (.SpecReports // [])[] | select(.State | IN("passed", "skipped", "pending") | not)] |
      .[:$max][] |
      "❌ [" + (.State | ascii_upcase) + "] [" + .LeafNodeType + "]" +
      (if .ContainerHierarchyTexts then " " + (.ContainerHierarchyTexts | join(" ")) else "" end) +
      (if .LeafNodeText != "" then " " + .LeafNodeText else "" end) +
      "\n   📍 " + .LeafNodeLocation.FileName + ":" + (.LeafNodeLocation.LineNumber | tostring)' \
      "$REPORT_FILE"
    if [[ "$FAILED_COUNT" -gt "$MAX_LISTED_FAILURES" ]]; then
      more=$((FAILED_COUNT - MAX_LISTED_FAILURES))
      noun="tests"; [[ "$more" -eq 1 ]] && noun="test"
      echo "…and ${more} more failed ${noun}. See the run for the full list."
    fi
  fi

  echo "EOF"
} >> "$GITHUB_OUTPUT"

echo "Summary generated (Failed: ${FAILED_COUNT}, Passed: ${PASSED_COUNT})"

# Ginkgo exits 0 when a focus matches nothing. A focused run must not become green
# without executing a spec, whether the focus came from a caller or a failed-only rerun.
# The policy is the same when the focus did select specs and they all skipped themselves,
# but the message is not: there the focus was right and the run lacked what the specs need.
if [[ "${FOCUS_ACTIVE:-false}" == "true" && "$((PASSED_COUNT + FAILED_COUNT))" -eq 0 ]]; then
  if [[ "$SELECTED_COUNT" -gt 0 ]]; then
    EMPTY_REASON="The focus selected ${SELECTED_COUNT} ${SPEC_NOUN} and every one skipped itself at run time${SKIP_REASON:+: ${SKIP_REASON}}"
  else
    EMPTY_REASON="This focus matched no specs"
  fi
  if [[ "${EMPTY_SELECTION_CONCLUSION:-failure}" == "neutral" ]]; then
    echo "::warning::${EMPTY_REASON}; reporting a neutral empty selection"
  else
    echo "::error::${EMPTY_REASON}"
    exit 1
  fi
fi
