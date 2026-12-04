#!/usr/bin/env bats
# shellcheck disable=SC2016 # GitHub expressions are literal test fixtures.

ACTION="${ACTION:-$BATS_TEST_DIRNAME/../action.yml}"
START="$BATS_TEST_DIRNAME/../src/start.sh"

@test "caller limit inputs default to existing limits and reach start" {
  run grep -A4 '^  max-repeat:' "$ACTION"
  [ "$status" -eq 0 ]
  [[ "$output" == *"default: '10'"* ]]
  run grep -A4 '^  max-runs:' "$ACTION"
  [ "$status" -eq 0 ]
  [[ "$output" == *"default: '5'"* ]]
  grep -Fq 'INPUT_MAX_REPEAT: ${{ inputs.max-repeat }}' "$ACTION"
  grep -Fq 'INPUT_MAX_RUNS: ${{ inputs.max-runs }}' "$ACTION"
}

@test "action metadata exposes one target-selection input and defaults its options" {
  run grep -A3 '^  allowed-targets:' "$ACTION"
  [ "$status" -eq 0 ]
  [[ "$output" == *"default: 'pro oss'"* ]]
  [ "$(grep -Fc '  target-name:' "$ACTION")" -eq 1 ]

  run grep -Fq 'parse-target:' "$ACTION"
  [ "$status" -ne 0 ]
  run grep -Fq 'current-target:' "$ACTION"
  [ "$status" -ne 0 ]

  grep -Fq 'target:' "$ACTION"
  grep -Fq 'value: ${{ steps.start.outputs.target }}' "$ACTION"
  grep -Fq 'reason-title:' "$ACTION"
  grep -Fq 'value: ${{ steps.start.outputs.reason-title }}' "$ACTION"
  grep -Fq 'reason-guidance:' "$ACTION"
  grep -Fq 'value: ${{ steps.start.outputs.reason-guidance }}' "$ACTION"
}

@test "start step passes target configuration without a separate parse toggle" {
  grep -Fq 'INPUT_ALLOWED_TARGETS: ${{ inputs.allowed-targets }}' "$ACTION"
  grep -Fq 'INPUT_TARGET_NAME: ${{ inputs.target-name }}' "$ACTION"
  run grep -Fq 'INPUT_PARSE_TARGET:' "$ACTION"
  [ "$status" -ne 0 ]
}

@test "action metadata owns the allowed-target default" {
  run grep -Fq 'INPUT_ALLOWED_TARGETS-pro oss' "$START"
  [ "$status" -ne 0 ]
}

@test "fork support is opt-in and exposes the repository relationship" {
  run grep -A3 '^  allow-forks:' "$ACTION"
  [ "$status" -eq 0 ]
  [[ "$output" == *"default: 'false'"* ]]
  grep -Fq 'INPUT_ALLOW_FORKS: ${{ inputs.allow-forks }}' "$ACTION"
  grep -Fq 'is-fork:' "$ACTION"
  grep -Fq 'value: ${{ steps.start.outputs.is-fork }}' "$ACTION"
}

@test "the app inputs are optional, mint once, and reach every mode" {
  run grep -A3 '^  app-client-id:' "$ACTION"
  [[ "$output" == *"default: ''"* ]]
  run grep -A3 '^  app-private-key:' "$ACTION"
  [[ "$output" == *"default: ''"* ]]
  grep -Fq "if: inputs.app-client-id != '' && inputs.app-private-key != ''" "$ACTION"
  [ "$(grep -Fc 'INPUT_APP_TOKEN: ${{ steps.app-token.outputs.token }}' "$ACTION")" -eq 3 ]
}

@test "start builds the label filter checker and passes it to start.sh" {
  grep -Fq 'go-version-file: ${{ github.action_path }}/src/labelfilter/go.mod' "$ACTION"
  grep -Fq 'rm -f "$RUNNER_TEMP/labelfilter" && timeout 120 go build -C "${{ github.action_path }}/src/labelfilter" -o "$RUNNER_TEMP/labelfilter" .' "$ACTION"
  grep -Fq 'INPUT_LABELFILTER_BIN: ${{ runner.temp }}/labelfilter' "$ACTION"
  grep -Fq 'LABELFILTER_BIN="${INPUT_LABELFILTER_BIN:-}"' "$START"
}

@test "a failed Go setup or build cannot stop start mode" {
  for step in "Set up Go" "Build the label filter checker"; do
    run yq -r ".runs.steps[] | select(.name == \"$step\") | .\"continue-on-error\"" "$ACTION"
    [ "$output" = "true" ]
  done
  run yq -r '.runs.steps[] | select(.name == "Build the label filter checker") | .env | to_entries | map(.key + "=" + .value) | join(",")' "$ACTION"
  [ "$output" = "GOFLAGS=,GOWORK=off,GOAMD64=v1,GOOS=,GOARCH=" ]
}
