#!/usr/bin/env bats
# Contract tests for the composite-action seam that shell unit tests cannot run.

ACTION="$BATS_TEST_DIRNAME/../action.yml"
@test "all action scripts can be run directly" {
  for script in resolve-rerun-focus execute-tests generate-summary derive-conclusion upload-report; do
    [ -x "$BATS_TEST_DIRNAME/../src/$script.sh" ]
  done
}

@test "declares an optional ginkgo-focus input" {
  run grep -A4 '^  ginkgo-focus:' "$ACTION"
  [ "$status" -eq 0 ]
  [[ "$output" == *'required: false'* ]]
  [[ "$output" == *'default: ""'* ]]
}

@test "failed-only rerun focus takes precedence over requested focus" {
  run grep -F 'GINKGO_FOCUS: ${{ steps.rerun-focus.outputs.focus || inputs.ginkgo-focus }}' "$ACTION"
  [ "$status" -eq 0 ]
}

@test "summary and upload treat either focus source as a partial run" {
  local expected="FOCUS_ACTIVE: \${{ steps.rerun-focus.outputs.focus != '' || inputs.ginkgo-focus != '' }}"
  run grep -F "$expected" "$ACTION"
  [ "$status" -eq 0 ]
  [ "$(grep -Fc "$expected" "$ACTION")" -eq 2 ]
}

@test "declares the empty-selection policy and conclusion outputs" {
  run grep -A4 '^  empty-selection-conclusion:' "$ACTION"
  [ "$status" -eq 0 ]
  [[ "$output" == *'required: false'* ]]
  [[ "$output" == *'default: ""'* ]]

  grep -Fq 'value: ${{ steps.derive-conclusion.outputs.check-conclusion }}' "$ACTION"
  grep -Fq 'value: ${{ steps.derive-conclusion.outputs.check-summary }}' "$ACTION"
}

@test "derived-failure enforcement is optional and disabled by default" {
  run grep -A4 '^  fail-on-derived-failure:' "$ACTION"
  [ "$status" -eq 0 ]
  [[ "$output" == *'required: false'* ]]
  [[ "$output" == *'default: "false"'* ]]

  run grep -A10 '^    - name: Derive check conclusion' "$ACTION"
  [ "$status" -eq 0 ]
  [[ "$output" == *'INPUT_FAIL_ON_DERIVED_FAILURE: ${{ inputs.fail-on-derived-failure }}'* ]]
}

@test "an enforcement request runs the conclusion step so its prerequisite can be validated" {
  run grep -A10 '^    - name: Derive check conclusion' "$ACTION"
  [ "$status" -eq 0 ]
  [[ "$output" == *"inputs.empty-selection-conclusion != '' || inputs.fail-on-derived-failure != 'false'"* ]]
}

@test "derives a conclusion after the test command regardless of its result" {
  run grep -A8 '^    - name: Derive check conclusion' "$ACTION"
  [ "$status" -eq 0 ]
  [[ "$output" == *'id: derive-conclusion'* ]]
  [[ "$output" == *"if: always() && (inputs.empty-selection-conclusion != '' || inputs.fail-on-derived-failure != 'false')"* ]]
  [[ "$output" == *'INPUT_EMPTY_SELECTION_CONCLUSION: ${{ inputs.empty-selection-conclusion }}'* ]]
  [[ "$output" == *'INPUT_FOCUS: ${{ steps.rerun-focus.outputs.focus || inputs.ginkgo-focus }}'* ]]
}

@test "the summary and conclusion steps share the empty-selection policy" {
  run grep -A8 '^    - name: Generate failure summary' "$ACTION"
  [ "$status" -eq 0 ]
  [[ "$output" == *'EMPTY_SELECTION_CONCLUSION: ${{ inputs.empty-selection-conclusion }}'* ]]
}

@test "report upload still runs after an enforced conclusion failure" {
  run grep -A2 '^    - name: Check GCP auth for report upload' "$ACTION"
  [ "$status" -eq 0 ]
  [[ "$output" == *"if: always() && inputs.upload-report == 'true'"* ]]

  run grep -A2 '^    - name: Upload Ginkgo report to GCS' "$ACTION"
  [ "$status" -eq 0 ]
  [[ "$output" == *"if: always() && inputs.upload-report == 'true'"* ]]
}
