#!/usr/bin/env bats
# Decision-table coverage for resolve-config.sh.
# Pure env-in, GITHUB_OUTPUT-out — no external CLIs to mock.

SCRIPT="$BATS_TEST_DIRNAME/../src/resolve-config.sh"

# Non-empty schema value reused across happy-path tests.
SCHEMA='{"type":"object"}'

setup() {
  export GITHUB_OUTPUT
  GITHUB_OUTPUT="$(mktemp)"
}

teardown() {
  rm -f "$GITHUB_OUTPUT"
}

run_script() {
  local provider="$1" effort="$2" schema="${3-$SCHEMA}"
  run env \
    INPUT_PROVIDER="$provider" \
    INPUT_EFFORT="$effort" \
    INPUT_OUTPUT_SCHEMA="$schema" \
    GITHUB_OUTPUT="$GITHUB_OUTPUT" "$SCRIPT"
}

# Session-mode rows: agent set, optional session key and timeout.
# ANTHROPIC_FEDERATION_RULE_ID is unset explicitly so the credential
# rows stay deterministic regardless of the invoking environment.
run_script_session() {
  local provider="$1" agent="$2" key="$3" timeout="${4-1200}" effort="${5-medium}"
  run env -u ANTHROPIC_FEDERATION_RULE_ID \
    INPUT_PROVIDER="$provider" \
    INPUT_EFFORT="$effort" \
    INPUT_OUTPUT_SCHEMA="$SCHEMA" \
    INPUT_AGENT="$agent" \
    INPUT_ANTHROPIC_SESSION_KEY="$key" \
    INPUT_SESSION_TIMEOUT="$timeout" \
    GITHUB_OUTPUT="$GITHUB_OUTPUT" "$SCRIPT"
}

# max-tokens rows: single-call mode with an explicit INPUT_MAX_TOKENS.
run_script_tokens() {
  local provider="$1" tokens="$2"
  run env \
    INPUT_PROVIDER="$provider" \
    INPUT_EFFORT=medium \
    INPUT_OUTPUT_SCHEMA="$SCHEMA" \
    INPUT_MAX_TOKENS="$tokens" \
    GITHUB_OUTPUT="$GITHUB_OUTPUT" "$SCRIPT"
}

assert_kv() {
  local want="$1=$2" actual
  actual=$(grep "^$1=" "$GITHUB_OUTPUT" | tail -n1)
  [ "$actual" = "$want" ] || {
    echo "want: $want"
    echo "got:  $actual"
    cat "$GITHUB_OUTPUT"
    return 1
  }
}

@test "partial GitHub App inputs skip before resource creation" {
  export INPUT_GITHUB_APP_ID=123
  run_script_session anthropic agent sk-key
  assert_kv proceed false
  [[ "$output" == *"all four github-app inputs"* ]]
}

@test "GitHub App inputs require a session and vault" {
  export INPUT_GITHUB_APP_ID=123 INPUT_GITHUB_APP_INSTALLATION_ID=456
  export INPUT_GITHUB_APP_PRIVATE_KEY=private INPUT_GITHUB_APP_REPOSITORY=org/repo
  run_script_session anthropic agent sk-key
  assert_kv proceed false
  [[ "$output" == *"require agent and vault-id"* ]]
}

@test "each missing GitHub App input skips with a vault configured" {
  local name
  for name in INPUT_GITHUB_APP_ID INPUT_GITHUB_APP_INSTALLATION_ID INPUT_GITHUB_APP_PRIVATE_KEY INPUT_GITHUB_APP_REPOSITORY; do
    export INPUT_GITHUB_APP_ID=123 INPUT_GITHUB_APP_INSTALLATION_ID=456
    export INPUT_GITHUB_APP_PRIVATE_KEY=private INPUT_GITHUB_APP_REPOSITORY=org/repo INPUT_VAULT_ID=vlt
    export "$name="
    : > "$GITHUB_OUTPUT"
    run_script_session anthropic agent sk-key
    assert_kv proceed false
  done
}

@test "complete GitHub App inputs proceed with a session and vault" {
  export INPUT_GITHUB_APP_ID=123 INPUT_GITHUB_APP_INSTALLATION_ID=456
  export INPUT_GITHUB_APP_PRIVATE_KEY=private INPUT_GITHUB_APP_REPOSITORY=org/repo INPUT_VAULT_ID=vlt
  run_script_session anthropic agent sk-key
  assert_kv proceed true
}

# --- happy path: provider=anthropic × 3 effort levels ------------------------

@test "anthropic:low → model=claude-haiku-4-5, proceed=true" {
  run_script anthropic low
  [ "$status" -eq 0 ]
  assert_kv proceed true
  assert_kv model claude-haiku-4-5
}

@test "anthropic:medium → model=claude-sonnet-4-6, proceed=true" {
  run_script anthropic medium
  [ "$status" -eq 0 ]
  assert_kv proceed true
  assert_kv model claude-sonnet-4-6
}

@test "anthropic:high → model=claude-opus-4-7, proceed=true" {
  run_script anthropic high
  [ "$status" -eq 0 ]
  assert_kv proceed true
  assert_kv model claude-opus-4-7
}

# --- openai happy path -------------------------------------------------------

@test "openai:low → model=gpt-5.4-mini, proceed=true" {
  run_script openai low
  [ "$status" -eq 0 ]
  assert_kv proceed true
  assert_kv model gpt-5.4-mini
}

@test "openai:medium → model=gpt-5.3-codex, proceed=true" {
  run_script openai medium
  [ "$status" -eq 0 ]
  assert_kv proceed true
  assert_kv model gpt-5.3-codex
}

@test "openai:high → model=gpt-5.4, proceed=true" {
  run_script openai high
  [ "$status" -eq 0 ]
  assert_kv proceed true
  assert_kv model gpt-5.4
}

# --- input validation --------------------------------------------------------

@test "invalid provider → proceed=false, reason mentions valid list" {
  run_script bedrock medium
  [ "$status" -eq 0 ]
  assert_kv proceed false
  grep -q 'reason=.*invalid provider' "$GITHUB_OUTPUT" || {
    cat "$GITHUB_OUTPUT"; return 1;
  }
}

@test "invalid effort on anthropic → proceed=false, reason mentions effort" {
  run_script anthropic extreme
  [ "$status" -eq 0 ]
  assert_kv proceed false
  grep -q 'reason=.*invalid effort' "$GITHUB_OUTPUT" || {
    cat "$GITHUB_OUTPUT"; return 1;
  }
}

@test "invalid effort on openai → proceed=false, reason mentions effort" {
  run_script openai extreme
  [ "$status" -eq 0 ]
  assert_kv proceed false
  grep -q 'reason=.*invalid effort' "$GITHUB_OUTPUT" || {
    cat "$GITHUB_OUTPUT"; return 1;
  }
}

# --- schema is the contract --------------------------------------------------

@test "empty output-schema → proceed=false, reason mentions schema" {
  run_script anthropic medium ""
  [ "$status" -eq 0 ]
  assert_kv proceed false
  grep -q 'reason=.*output-schema is required' "$GITHUB_OUTPUT" || {
    cat "$GITHUB_OUTPUT"; return 1;
  }
}

@test "whitespace-only output-schema → proceed=false" {
  run_script anthropic medium "   "
  [ "$status" -eq 0 ]
  assert_kv proceed false
  grep -q 'reason=.*output-schema is required' "$GITHUB_OUTPUT" || {
    cat "$GITHUB_OUTPUT"; return 1;
  }
}

# --- session mode (agent set) -------------------------------------------------

@test "agent + anthropic + session key → proceed=true, mode=session, model empty" {
  run_script_session anthropic pr-review-lead sk-test-key
  [ "$status" -eq 0 ]
  assert_kv proceed true
  assert_kv mode session
  assert_kv model ""
  assert_kv packages "anthropic jsonschema"
}

@test "session key without agent → single mode with a warning naming the wiring" {
  run env \
    INPUT_PROVIDER=anthropic \
    INPUT_EFFORT=medium \
    INPUT_OUTPUT_SCHEMA="$SCHEMA" \
    INPUT_ANTHROPIC_SESSION_KEY=sk-test-key \
    GITHUB_OUTPUT="$GITHUB_OUTPUT" "$SCRIPT"
  [ "$status" -eq 0 ]
  assert_kv proceed true
  assert_kv mode single
  echo "$output" | grep -q '::warning::.*anthropic-session-key is set but agent is empty' || {
    echo "$output"; return 1;
  }
}

@test "agent + openai → proceed=false, reason says anthropic-only" {
  run_script_session openai pr-review-lead sk-test-key
  [ "$status" -eq 0 ]
  assert_kv proceed false
  grep -q 'reason=.*anthropic-only' "$GITHUB_OUTPUT" || {
    cat "$GITHUB_OUTPUT"; return 1;
  }
}

@test "agent + invalid provider → proceed=false, reason says anthropic-only" {
  run_script_session bedrock pr-review-lead sk-test-key
  [ "$status" -eq 0 ]
  assert_kv proceed false
  grep -q 'reason=.*anthropic-only' "$GITHUB_OUTPUT" || {
    cat "$GITHUB_OUTPUT"; return 1;
  }
}

@test "agent + anthropic without any credential → proceed=false, reason names both options" {
  run_script_session anthropic pr-review-lead ""
  [ "$status" -eq 0 ]
  assert_kv proceed false
  grep -q 'reason=.*anthropic-session-key' "$GITHUB_OUTPUT" || {
    cat "$GITHUB_OUTPUT"; return 1;
  }
  grep -q 'reason=.*federation' "$GITHUB_OUTPUT" || {
    cat "$GITHUB_OUTPUT"; return 1;
  }
}

@test "agent + no key + federation env → proceed=true, mode=session" {
  run env \
    ANTHROPIC_FEDERATION_RULE_ID=fdrl_dummy_test_value \
    INPUT_PROVIDER=anthropic \
    INPUT_EFFORT=medium \
    INPUT_OUTPUT_SCHEMA="$SCHEMA" \
    INPUT_AGENT=pr-review-lead \
    INPUT_ANTHROPIC_SESSION_KEY="" \
    INPUT_SESSION_TIMEOUT=1200 \
    GITHUB_OUTPUT="$GITHUB_OUTPUT" "$SCRIPT"
  [ "$status" -eq 0 ]
  assert_kv proceed true
  assert_kv mode session
  assert_kv packages "anthropic jsonschema"
}

@test "agent + non-numeric timeout → proceed=false, reason mentions timeout" {
  run_script_session anthropic pr-review-lead sk-test-key never
  [ "$status" -eq 0 ]
  assert_kv proceed false
  grep -q 'reason=.*session-timeout-seconds' "$GITHUB_OUTPUT" || {
    cat "$GITHUB_OUTPUT"; return 1;
  }
}

@test "agent + zero timeout → proceed=false" {
  run_script_session anthropic pr-review-lead sk-test-key 0
  [ "$status" -eq 0 ]
  assert_kv proceed false
}

@test "agent ignores effort — invalid effort still proceeds in session mode" {
  run_script_session anthropic pr-review-lead sk-test-key 1200 extreme
  [ "$status" -eq 0 ]
  assert_kv proceed true
  assert_kv mode session
}

@test "agent unset → mode=single, packages track the provider" {
  run_script anthropic medium
  [ "$status" -eq 0 ]
  assert_kv proceed true
  assert_kv mode single
  assert_kv packages anthropic
  run_script openai medium
  [ "$status" -eq 0 ]
  assert_kv packages openai
}

@test "empty schema wins over agent — schema skip fires first" {
  run env \
    INPUT_PROVIDER=anthropic \
    INPUT_EFFORT=medium \
    INPUT_OUTPUT_SCHEMA="" \
    INPUT_AGENT=pr-review-lead \
    INPUT_ANTHROPIC_SESSION_KEY=sk-test-key \
    GITHUB_OUTPUT="$GITHUB_OUTPUT" "$SCRIPT"
  [ "$status" -eq 0 ]
  assert_kv proceed false
  grep -q 'reason=.*output-schema is required' "$GITHUB_OUTPUT" || {
    cat "$GITHUB_OUTPUT"; return 1;
  }
}

# --- max-tokens (single-call mode) -------------------------------------------
# 21333 is the largest max_tokens the Anthropic SDK accepts without streaming:
# 3600 s * max_tokens / 128000 must stay at or under 600 s.

@test "max-tokens unset → proceed=true (default applies)" {
  run_script anthropic medium
  [ "$status" -eq 0 ]
  assert_kv proceed true
}

@test "max-tokens empty → proceed=true (default applies)" {
  run_script_tokens anthropic ""
  [ "$status" -eq 0 ]
  assert_kv proceed true
}

@test "max-tokens 4096 and 16000 → proceed=true" {
  run_script_tokens anthropic 4096
  [ "$status" -eq 0 ]
  assert_kv proceed true
  run_script_tokens anthropic 16000
  [ "$status" -eq 0 ]
  assert_kv proceed true
}

@test "max-tokens at the SDK bound (21333) → proceed=true" {
  run_script_tokens anthropic 21333
  [ "$status" -eq 0 ]
  assert_kv proceed true
}

@test "max-tokens above the SDK bound (21334) on anthropic → proceed=false, reason names the bound" {
  run_script_tokens anthropic 21334
  [ "$status" -eq 0 ]
  assert_kv proceed false
  grep -q 'reason=.*max-tokens.*above 21333' "$GITHUB_OUTPUT" || {
    cat "$GITHUB_OUTPUT"; return 1;
  }
}

@test "max-tokens far above the bound does not overflow shell arithmetic" {
  run_script_tokens anthropic 99999999999999999999999999
  [ "$status" -eq 0 ]
  assert_kv proceed false
  grep -q 'reason=.*above 21333' "$GITHUB_OUTPUT" || {
    cat "$GITHUB_OUTPUT"; return 1;
  }
}

@test "max-tokens with leading zeros is compared as a number" {
  run_script_tokens anthropic 0008192
  [ "$status" -eq 0 ]
  assert_kv proceed true
  run_script_tokens anthropic 0021334
  [ "$status" -eq 0 ]
  assert_kv proceed false
}

@test "max-tokens zero → proceed=false, reason says positive integer" {
  run_script_tokens anthropic 0
  [ "$status" -eq 0 ]
  assert_kv proceed false
  grep -q 'reason=.*max-tokens.*positive integer' "$GITHUB_OUTPUT" || {
    cat "$GITHUB_OUTPUT"; return 1;
  }
  run_script_tokens anthropic 000
  [ "$status" -eq 0 ]
  assert_kv proceed false
}

@test "max-tokens non-numeric, negative, fractional or padded → proceed=false" {
  local bad
  for bad in lots -5 4096.5 "4096 " " 4096" 1e3; do
    : > "$GITHUB_OUTPUT"
    run_script_tokens anthropic "$bad"
    [ "$status" -eq 0 ]
    assert_kv proceed false
    grep -q 'reason=.*invalid max-tokens' "$GITHUB_OUTPUT" || {
      echo "value: '$bad'"; cat "$GITHUB_OUTPUT"; return 1;
    }
  done
}

@test "max-tokens invalid on openai → proceed=false" {
  run_script_tokens openai lots
  [ "$status" -eq 0 ]
  assert_kv proceed false
  grep -q 'reason=.*invalid max-tokens' "$GITHUB_OUTPUT" || {
    cat "$GITHUB_OUTPUT"; return 1;
  }
}

@test "max-tokens above 21333 is fine on openai (the SDK bound is anthropic-only)" {
  run_script_tokens openai 50000
  [ "$status" -eq 0 ]
  assert_kv proceed true
  assert_kv model gpt-5.3-codex
}

@test "max-tokens is ignored in session mode" {
  run env -u ANTHROPIC_FEDERATION_RULE_ID \
    INPUT_PROVIDER=anthropic \
    INPUT_EFFORT=medium \
    INPUT_OUTPUT_SCHEMA="$SCHEMA" \
    INPUT_AGENT=pr-review-lead \
    INPUT_ANTHROPIC_SESSION_KEY=sk-test-key \
    INPUT_MAX_TOKENS=lots \
    GITHUB_OUTPUT="$GITHUB_OUTPUT" "$SCRIPT"
  [ "$status" -eq 0 ]
  assert_kv proceed true
  assert_kv mode session
}

@test "a newline in a rejected input cannot add outputs through the reason" {
  run_script_tokens anthropic $'1\nproceed=true'
  [ "$status" -eq 0 ]
  assert_kv proceed false
  [ "$(grep -c '^proceed=' "$GITHUB_OUTPUT")" -eq 1 ]
}

# --- input-file-mode ---------------------------------------------------------

# input-file-mode rows: an explicit INPUT_INPUT_FILE_MODE, with or without
# an agent. A key stands in for the credential so only the mode decides.
run_script_file_mode() {
  local mode="$1" agent="${2-}"
  run env -u ANTHROPIC_FEDERATION_RULE_ID \
    INPUT_PROVIDER=anthropic \
    INPUT_EFFORT=medium \
    INPUT_OUTPUT_SCHEMA="$SCHEMA" \
    INPUT_AGENT="$agent" \
    INPUT_ANTHROPIC_SESSION_KEY=sk-test-key \
    INPUT_INPUT_FILE_MODE="$mode" \
    GITHUB_OUTPUT="$GITHUB_OUTPUT" "$SCRIPT"
}

@test "input-file-mode unset or empty → inline, single mode still proceeds" {
  run_script anthropic medium
  [ "$status" -eq 0 ]
  assert_kv proceed true
  run_script_file_mode ""
  [ "$status" -eq 0 ]
  assert_kv proceed true
  assert_kv mode single
}

@test "input-file-mode inline without agent → proceed=true" {
  run_script_file_mode inline
  [ "$status" -eq 0 ]
  assert_kv proceed true
  assert_kv mode single
}

@test "input-file-mode mount and both with agent → proceed=true, mode=session" {
  for mode in mount both; do
    : > "$GITHUB_OUTPUT"
    run_script_file_mode "$mode" qa-team-flake-fixer
    [ "$status" -eq 0 ]
    assert_kv proceed true
    assert_kv mode session
  done
}

@test "input-file-mode mount or both without agent → proceed=false, reason names agent" {
  for mode in mount both; do
    : > "$GITHUB_OUTPUT"
    run_script_file_mode "$mode"
    [ "$status" -eq 0 ]
    assert_kv proceed false
    grep -q "^reason=input-file-mode '$mode' needs agent" "$GITHUB_OUTPUT"
  done
}

@test "input-file-mode with a blank agent → proceed=false" {
  run_script_file_mode mount "   "
  [ "$status" -eq 0 ]
  assert_kv proceed false
}

@test "unknown input-file-mode → proceed=false, reason lists the valid modes" {
  for mode in Mount upload "mount both"; do
    : > "$GITHUB_OUTPUT"
    run_script_file_mode "$mode" qa-team-flake-fixer
    [ "$status" -eq 0 ]
    assert_kv proceed false
    grep -q "^reason=invalid input-file-mode .*valid: inline, mount, both" "$GITHUB_OUTPUT"
  done
}

# --- missing required envs ---------------------------------------------------

@test "missing INPUT_PROVIDER fails loudly" {
  run env -u INPUT_PROVIDER \
    INPUT_EFFORT=medium \
    INPUT_OUTPUT_SCHEMA="$SCHEMA" \
    GITHUB_OUTPUT="$GITHUB_OUTPUT" "$SCRIPT"
  [ "$status" -ne 0 ]
}

@test "missing INPUT_EFFORT fails loudly" {
  run env -u INPUT_EFFORT \
    INPUT_PROVIDER=anthropic \
    INPUT_OUTPUT_SCHEMA="$SCHEMA" \
    GITHUB_OUTPUT="$GITHUB_OUTPUT" "$SCRIPT"
  [ "$status" -ne 0 ]
}

@test "missing INPUT_OUTPUT_SCHEMA fails loudly" {
  run env -u INPUT_OUTPUT_SCHEMA \
    INPUT_PROVIDER=anthropic \
    INPUT_EFFORT=medium \
    GITHUB_OUTPUT="$GITHUB_OUTPUT" "$SCRIPT"
  [ "$status" -ne 0 ]
}
