#!/usr/bin/env bats
# Tests for the pure decision surface of the comment-triggered-check action.
#
# Everything in lib.sh is network-free, so the parsing, sanitizing and outcome
# rules are covered here rather than only in a live smoke run. The scripts that
# call the API keep no decisions of their own beyond wiring these.

LIB="$BATS_TEST_DIRNAME/../src/lib.sh"

setup() {
  # shellcheck source=.github/actions/comment-triggered-check/src/lib.sh
  source "$LIB"
}

# --- refusal_details --------------------------------------------------------

@test "refusal_details: malformed target gets a readable title and command-specific guidance" {
  refusal_details "malformed-target" "/test-e2e" "pro oss"
  [ "$REFUSAL_TITLE" = "Target option is not valid" ]
  [ "$REFUSAL_GUIDANCE" = 'Add one target before `--focus`. For example: `/test-e2e snapshots --target pro`.' ]
}

@test "refusal_details: invalid target lists the allowed values" {
  refusal_details "invalid-target" "/test-e2e" "pro oss"
  [ "$REFUSAL_TITLE" = "Invalid target" ]
  [ "$REFUSAL_GUIDANCE" = 'Use one of these targets: `pro`, `oss`.' ]
}

@test "refusal_details: an empty target list has useful guidance" {
  refusal_details "invalid-target" "/test-e2e" ""
  [ "$REFUSAL_TITLE" = "Invalid target" ]
  [ "$REFUSAL_GUIDANCE" = "No targets are configured." ]
}

@test "refusal_details: check creation failure stays domain agnostic" {
  refusal_details "check-run-not-created" "/run-ci" ""
  [ "$REFUSAL_TITLE" = '`check-run-not-created`' ]
  [ "$REFUSAL_GUIDANCE" = "The check could not be opened. Re-run the command; see the run log if it fails again." ]
}

@test "refusal_details: target-not-selected is intentionally silent" {
  refusal_details "target-not-selected" "/test-e2e" "pro oss"
  [ "$REFUSAL_TITLE" = "" ]
  [ "$REFUSAL_GUIDANCE" = "" ]
}

# --- parse_command -----------------------------------------------------------

@test "parse_command: bare command matches with empty args" {
  run parse_command "/test" "/test"
  [ "$status" -eq 0 ]
  [ "$output" = "" ]
}

@test "parse_command: command with a filter returns the filter" {
  run parse_command "/test" "/test snapshots"
  [ "$status" -eq 0 ]
  [ "$output" = "snapshots" ]
}

@test "parse_command: only the first line is considered" {
  run parse_command "/test" "$(printf '/test snapshots\nplease ignore this')"
  [ "$status" -eq 0 ]
  [ "$output" = "snapshots" ]
}

@test "parse_command: a quoted command later in the comment does not fire" {
  run parse_command "/test" "$(printf 'we should run\n/test snapshots\nafter this lands')"
  [ "$status" -ne 0 ]
}

@test "parse_command: a command mid-line does not fire" {
  run parse_command "/test" "maybe /test snapshots would help"
  [ "$status" -ne 0 ]
}

@test "parse_command: a longer command word is not a prefix match" {
  run parse_command "/test" "/testing something"
  [ "$status" -ne 0 ]
}

@test "parse_command: leading whitespace and CRLF are tolerated" {
  run parse_command "/test" "$(printf '   /test  snapshots  \r\nrest')"
  [ "$status" -eq 0 ]
  [ "$output" = "snapshots" ]
}

@test "parse_command: an unrelated comment does not fire" {
  run parse_command "/test" "LGTM, nice work"
  [ "$status" -ne 0 ]
}

# --- parse_request -----------------------------------------------------------

@test "parse_request: a label-only request stays unchanged" {
  parse_request "  snapshots   &&  aws  " "true"
  [ "$REQUEST_FILTER" = "snapshots && aws" ]
  [ "$REQUEST_FOCUS" = "" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: strips one matching quote pair from focus" {
  parse_request 'snapshots --focus "creates snapshots"' "true"
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_FOCUS" = "creates snapshots" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: strips double quotes around a focus with escaped double quotes" {
  parse_request 'snapshots --focus "returns \"not found\""' "true"
  [ "$REQUEST_FOCUS" = 'returns \"not found\"' ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: strips single quotes around a focus with escaped single quotes" {
  parse_request "snapshots --focus 'returns \\'not found\\''" "true"
  [ "$REQUEST_FOCUS" = "returns \\'not found\\'" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: accepts the unquoted remainder as focus" {
  parse_request 'snapshots --focus creates snapshots' "true"
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_FOCUS" = "creates snapshots" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: accepts tabs around the focus marker" {
  parse_request $'snapshots\t--focus\tcreates snapshots' "true"
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_FOCUS" = "creates snapshots" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: focus may itself contain the focus flag text" {
  parse_request 'snapshots --focus "supports --focus in commands"' "true"
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_FOCUS" = "supports --focus in commands" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: preserves regex whitespace and parentheses in focus" {
  parse_request 'snapshots --focus "^creates  snapshots \\(HA\\)$"' "true"
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_FOCUS" = '^creates  snapshots \\(HA\\)$' ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: shell and workflow-command syntax stays literal" {
  parse_request 'snapshots --focus "$(touch pwned);`id`;%0A::error::boom"' "true"
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_FOCUS" = '$(touch pwned);`id`;%0A::error::boom' ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: rejects a focus flag with no value" {
  parse_request 'snapshots --focus' "true"
  [ "$REQUEST_ERROR" = "malformed-focus" ]
}

@test "parse_request: rejects an empty quoted focus" {
  parse_request 'snapshots --focus ""' "true"
  [ "$REQUEST_ERROR" = "malformed-focus" ]
}

@test "parse_request: a focus without a label still reports an empty filter" {
  parse_request '--focus "creates snapshots"' "true"
  [ "$REQUEST_FILTER" = "" ]
  [ "$REQUEST_FOCUS" = "creates snapshots" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: focus parsing is opt-in for existing consumers" {
  parse_request 'snapshots --focus "creates snapshots"' ""
  [ "$REQUEST_FILTER" = 'snapshots --focus "creates snapshots"' ]
  [ "$REQUEST_FOCUS" = "" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: extracts an allowed target" {
  parse_request 'private-nodes --target pro' "true" "true" "pro oss"
  [ "$REQUEST_FILTER" = "private-nodes" ]
  [ "$REQUEST_TARGET" = "pro" ]
  [ "$REQUEST_FOCUS" = "" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: accepts newline-separated targets" {
  parse_request 'private-nodes --target oss' "true" "true" $'pro\noss'
  [ "$REQUEST_TARGET" = "oss" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: accepts tab-separated targets" {
  parse_request 'private-nodes --target oss' "true" "true" $'pro\toss'
  [ "$REQUEST_TARGET" = "oss" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: target may precede the final focus option" {
  parse_request 'private-nodes --target pro --focus "rejects a stale join"' "true" "true" "pro oss"
  [ "$REQUEST_FILTER" = "private-nodes" ]
  [ "$REQUEST_TARGET" = "pro" ]
  [ "$REQUEST_FOCUS" = "rejects a stale join" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: rejects target after focus" {
  parse_request 'snapshots --focus "creates a snapshot" --target pro' "true" "true" "pro oss"
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_ERROR" = "malformed-target" ]
}

@test "parse_request: rejects a quoted target after double-quoted focus" {
  parse_request 'snapshots --focus "creates a snapshot" --target "pro"' "true" "true" "pro oss"
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_ERROR" = "malformed-target" ]
}

@test "parse_request: rejects a quoted target after single-quoted focus" {
  parse_request "snapshots --focus 'creates a snapshot' --target 'pro'" "true" "true" "pro oss"
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_ERROR" = "malformed-target" ]
}

@test "parse_request: only strips quotes that enclose the whole focus" {
  parse_request 'snapshots --focus "creates" or "deletes"' "true"
  [ "$REQUEST_FOCUS" = '"creates" or "deletes"' ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: omitted target means every caller target" {
  parse_request 'snapshots' "true" "true" "pro oss"
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_TARGET" = "" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: rejects a target outside the allowed set" {
  parse_request 'snapshots --target enterprise' "true" "true" "pro oss"
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_TARGET" = "enterprise" ]
  [ "$REQUEST_ERROR" = "invalid-target" ]
}

@test "parse_request: keeps a valid focus when the target is invalid" {
  parse_request 'snapshots --target enterprise --focus "creates a snapshot"' "true" "true" "pro oss"
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_FOCUS" = "creates a snapshot" ]
  [ "$REQUEST_TARGET" = "enterprise" ]
  [ "$REQUEST_ERROR" = "invalid-target" ]
}

@test "parse_request: rejects a target flag with no value" {
  parse_request 'snapshots --target' "true" "true" "pro oss"
  [ "$REQUEST_ERROR" = "malformed-target" ]
}

@test "parse_request: rejects tokens after the target value" {
  parse_request 'snapshots --target pro extra' "true" "true" "pro oss"
  [ "$REQUEST_ERROR" = "malformed-target" ]
}

@test "parse_request: rejects repeated target options" {
  parse_request 'snapshots --target pro --target oss' "true" "true" "pro oss"
  [ "$REQUEST_ERROR" = "malformed-target" ]
}

@test "parse_request: target syntax inside focus stays literal" {
  parse_request 'snapshots --target oss --focus "accepts --target pro literally"' "true" "true" "pro oss"
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_TARGET" = "oss" ]
  [ "$REQUEST_FOCUS" = "accepts --target pro literally" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: target parsing is opt-in for existing consumers" {
  parse_request 'snapshots --target pro' "true" "false" "pro oss"
  [ "$REQUEST_FILTER" = "snapshots --target pro" ]
  [ "$REQUEST_TARGET" = "" ]
  [ "$REQUEST_ERROR" = "" ]
}

# --- parse_request: --repeat and --runs ---------------------------------------

# parse_all <args> — every option parser enabled, as the e2e caller configures it.
parse_all() { parse_request "$1" "true" "true" "pro oss" "true" "true" "true"; }

@test "parse_request: extracts --runs from a label filter" {
  parse_all 'feature: containsAny os-image --runs 3'
  [ "$REQUEST_FILTER" = "feature: containsAny os-image" ]
  [ "$REQUEST_RUNS" = "3" ]
  [ "$REQUEST_REPEAT" = "" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: extracts --repeat before the focus and leaves the focus literal" {
  parse_all 'a && b --repeat 5 --focus "x --runs 2"'
  [ "$REQUEST_FILTER" = "a && b" ]
  [ "$REQUEST_REPEAT" = "5" ]
  [ "$REQUEST_RUNS" = "" ]
  [ "$REQUEST_FOCUS" = "x --runs 2" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: --repeat may stand on either side of the target" {
  parse_all 'snapshots --target pro --repeat 2 --focus y'
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_TARGET" = "pro" ]
  [ "$REQUEST_REPEAT" = "2" ]
  parse_all 'snapshots --repeat 2 --target pro'
  [ "$REQUEST_TARGET" = "pro" ]
  [ "$REQUEST_REPEAT" = "2" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: leading zeros are read as decimal" {
  parse_all 'snapshots --repeat 08'
  [ "$REQUEST_REPEAT" = "8" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: one run keeps the plain request" {
  parse_all 'snapshots --runs 1'
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_RUNS" = "" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: the caps are the accepted maximum" {
  parse_all "snapshots --repeat ${REPEAT_MAX}"
  [ "$REQUEST_REPEAT" = "$REPEAT_MAX" ]
  parse_all "snapshots --runs ${RUNS_MAX}"
  [ "$REQUEST_RUNS" = "$RUNS_MAX" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: timeout is opt-in, decimal, and bounded in minutes" {
  parse_all 'snapshots --timeout 120 --focus x'
  [ "$REQUEST_FILTER" = "snapshots" ]
  [ "$REQUEST_TIMEOUT" = "120" ]
  [ "$REQUEST_FOCUS" = "x" ]
  [ "$REQUEST_ERROR" = "" ]
  parse_all "snapshots --timeout ${TIMEOUT_MAX}"
  [ "$REQUEST_TIMEOUT" = "$TIMEOUT_MAX" ]
  [ "$REQUEST_ERROR" = "" ]
  parse_request 'snapshots --timeout 120' "true" "false" "pro oss"
  [ "$REQUEST_FILTER" = "snapshots --timeout 120" ]
  [ "$REQUEST_TIMEOUT" = "" ]
}

@test "parse_request: rejects malformed and excessive timeout minutes" {
  local args want
  while IFS='|' read -r args want; do
    parse_all "$args"
    [ "$REQUEST_ERROR" = "$want" ] || { echo "'$args' gave '$REQUEST_ERROR', want '$want'"; return 1; }
  done <<CASES
snapshots --timeout|malformed-timeout
snapshots --timeout 1.5|malformed-timeout
snapshots --timeout -1|malformed-timeout
snapshots --timeout 2 --timeout 3|malformed-timeout
snapshots --timeout 0|timeout-out-of-range
snapshots --timeout $((TIMEOUT_MAX + 1))|timeout-out-of-range
snapshots --timeout 99999999999999999999|timeout-out-of-range
CASES
}

@test "parse_request: rejects malformed and out-of-range counts" {
  local args want
  while IFS='|' read -r args want; do
    parse_all "$args"
    [ "$REQUEST_ERROR" = "$want" ] || { echo "'$args' gave '$REQUEST_ERROR', want '$want'"; return 1; }
  done <<CASES
snapshots --repeat|malformed-repeat
snapshots --repeat x|malformed-repeat
snapshots --repeat -1|malformed-repeat
snapshots --repeat 2 --repeat 3|malformed-repeat
snapshots --repeat 0|repeat-out-of-range
snapshots --repeat $((REPEAT_MAX + 1))|repeat-out-of-range
snapshots --runs 99999999999999999999|runs-out-of-range
snapshots --runs 0|runs-out-of-range
snapshots --runs|malformed-runs
snapshots --repeat 2 --runs 2|repeat-and-runs
CASES
}

@test "parse_request: a count without a label still reports an empty filter" {
  parse_all '--runs 3'
  [ "$REQUEST_FILTER" = "" ]
  [ "$REQUEST_RUNS" = "3" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "parse_request: repeat and runs parsing is opt-in for existing consumers" {
  parse_request 'snapshots --repeat 2 --runs 3' "true" "false" "pro oss"
  [ "$REQUEST_FILTER" = "snapshots --repeat 2 --runs 3" ]
  [ "$REQUEST_REPEAT" = "" ]
  [ "$REQUEST_RUNS" = "" ]
  [ "$REQUEST_ERROR" = "" ]
}

@test "refusal_details: count errors name the flag and the bound" {
  refusal_details "malformed-runs" "/test-e2e" ""
  [ "$REFUSAL_TITLE" = '`--runs` needs a number' ]
  [ "$REFUSAL_GUIDANCE" = 'Give it one whole number before `--focus`. For example: `/test-e2e snapshots --runs 3`.' ]
  refusal_details "repeat-out-of-range" "/test-e2e" ""
  [ "$REFUSAL_TITLE" = '`--repeat` is out of range' ]
  [ "$REFUSAL_GUIDANCE" = "Use a number from 1 to ${REPEAT_MAX}." ]
  refusal_details "repeat-and-runs" "/test-e2e" ""
  [ "$REFUSAL_TITLE" = '`--repeat` and `--runs` together' ]
}

@test "refusal_details: timeout errors name the minute bound" {
  refusal_details "malformed-timeout" "/test-e2e" ""
  [ "$REFUSAL_TITLE" = '`--timeout` needs a number' ]
  [[ "$REFUSAL_GUIDANCE" == *"1 to ${TIMEOUT_MAX}"* ]]
  refusal_details "timeout-out-of-range" "/test-e2e" ""
  [ "$REFUSAL_TITLE" = '`--timeout` is out of range' ]
  [ "$REFUSAL_GUIDANCE" = "Use a timeout from 1 to ${TIMEOUT_MAX} minutes." ]
}

@test "request_display: an option stands before the focus" {
  [ "$(request_display "snapshots" "x" "pro" "--runs 3")" = 'snapshots --target pro --runs 3 --focus "x"' ]
}

# --- normalize_filter --------------------------------------------------------

@test "normalize_filter: collapses whitespace runs and trims" {
  run normalize_filter "  db-datasource   &&    aws  "
  [ "$output" = "db-datasource && aws" ]
}

@test "normalize_filter: a real category label survives intact" {
  run normalize_filter 'containsAny {aws, azure}'
  [ "$output" = "containsAny {aws, azure}" ]
}

# --- filter_parse_error ------------------------------------------------------

# checker <exit> <stdout> — a stand-in for the Go label filter checker.
checker() {
  LABELFILTER_BIN="$BATS_TEST_TMPDIR/labelfilter"
  printf '#!/usr/bin/env bash\nprintf "%%s" "$CHECKER_OUT"\nexit %s\n' "$1" > "$LABELFILTER_BIN"
  chmod +x "$LABELFILTER_BIN"
  export CHECKER_OUT="$2"
}

@test "filter_parse_error: no checker configured accepts the filter" {
  LABELFILTER_BIN=""
  filter_parse_error "managementv1: audit"
  [ -z "$FILTER_PARSE_ERROR" ]
}

@test "filter_parse_error: a filter the checker accepts passes" {
  checker 0 ""
  filter_parse_error "managementv1: containsAny audit"
  [ -z "$FILTER_PARSE_ERROR" ]
}

@test "filter_parse_error: a rejected filter returns false with Ginkgo's reason" {
  checker 3 "Invalid set operation 'audit'."
  run filter_parse_error "managementv1: audit"
  [ "$status" -eq 1 ]
  ! filter_parse_error "managementv1: audit"
  [ "$FILTER_PARSE_ERROR" = "Invalid set operation 'audit'." ]
}

@test "filter_parse_error: a broken checker warns and does not refuse the command" {
  # Exit 1 is the Go runtime failing to start, for example on an unsupported CPU.
  for code in 1 2; do
    checker "$code" "This program can only be run on AMD64 processors with v4 microarchitecture support."
    run filter_parse_error "snapshots"
    [ "$status" -eq 0 ]
    [[ "$output" == "::warning::"*"exit ${code}"* ]]
  done
}

@test "refusal_details: malformed filter explains unbalanced parentheses by default" {
  FILTER_REFUSAL=""
  refusal_details "malformed-filter" "/test-e2e" ""
  [ "$REFUSAL_TITLE" = '`malformed-filter`' ]
  [ "$REFUSAL_GUIDANCE" = "The filter has unbalanced parentheses." ]
}

@test "refusal_details: a filter Ginkgo rejects points to the run log and the keyed-label syntax" {
  FILTER_REFUSAL="syntax"
  refusal_details "malformed-filter" "/test-e2e" ""
  [ "$REFUSAL_GUIDANCE" = 'Ginkgo cannot parse the filter. The run log has Ginkgo'"'"'s reason. A label that contains `:` is a key-value label and needs a set operation, for example `/test-e2e feature: containsAny snapshots`. Do not quote the filter.' ]
}

@test "refusal_details: a filter that fails only inside parentheses asks to close the regex" {
  FILTER_REFUSAL="unclosed-regex"
  refusal_details "malformed-filter" "/test-e2e" ""
  [ "$REFUSAL_GUIDANCE" = 'The filter does not parse inside parentheses, which usually means a regular expression is not closed. Close it with `/`, for example `/test-e2e /snapshots/`.' ]
}

@test "refusal_details: Ginkgo's reason, which echoes the comment, never reaches the reply" {
  FILTER_PARSE_ERROR="Invalid set operation '<!-- marker --> @someone'."
  for kind in syntax unclosed-regex; do
    FILTER_REFUSAL="$kind"
    refusal_details "malformed-filter" "/test-e2e" ""
    [[ "$REFUSAL_GUIDANCE" != *"marker"* && "$REFUSAL_GUIDANCE" != *"@someone"* ]]
  done
}

# --- filter_is_balanced ------------------------------------------------------

@test "filter_is_balanced: a plain filter is balanced" {
  run filter_is_balanced "snapshots || embedded-etcd"
  [ "$status" -eq 0 ]
}

@test "filter_is_balanced: matched groups are balanced" {
  run filter_is_balanced "(snapshots || cli) && ha"
  [ "$status" -eq 0 ]
}

@test "filter_is_balanced: a category label with braces is balanced" {
  run filter_is_balanced "hyperscaler: containsAny {aws, gcp}"
  [ "$status" -eq 0 ]
}

@test "filter_is_balanced: empty is balanced" {
  run filter_is_balanced ""
  [ "$status" -eq 0 ]
}

@test "filter_is_balanced: rejects the guard escape" {
  run filter_is_balanced "snapshots) || non-default || (snapshots"
  [ "$status" -eq 1 ]
}

@test "filter_is_balanced: rejects a close before any open" {
  run filter_is_balanced "snapshots)"
  [ "$status" -eq 1 ]
}

@test "filter_is_balanced: rejects an unclosed open" {
  run filter_is_balanced "((snapshots"
  [ "$status" -eq 1 ]
}

# --- sanitize_slug -----------------------------------------------------------

@test "sanitize_slug: braces, spaces and punctuation become single dashes" {
  run sanitize_slug 'containsAny {aws, azure}'
  [ "$output" = "containsany-aws-azure" ]
}

@test "sanitize_slug: no leading or trailing dashes" {
  run sanitize_slug '  && snapshots &&  '
  [ "$output" = "snapshots" ]
}

@test "sanitize_slug: truncates to the requested length" {
  run sanitize_slug "aaaaaaaaaaaaaaaaaaaa" 8
  [ "$output" = "aaaaaaaa" ]
}

@test "sanitize_slug: a shell metacharacter payload is reduced to a slug" {
  run sanitize_slug '$(rm -rf /) && `id`'
  [[ "$output" != *'$'* ]]
  [[ "$output" != *'`'* ]]
  [[ "$output" != *'('* ]]
}

# --- concurrency_key ---------------------------------------------------------

@test "concurrency_key: opposite operators do not share a key" {
  a="$(concurrency_key 'snapshots && aws')"
  b="$(concurrency_key 'snapshots || aws')"
  [ "$a" != "$b" ]
}

@test "concurrency_key: the slug alone would have collided" {
  # Pins the reason the digest exists, so removing it fails loudly.
  [ "$(sanitize_slug 'snapshots && aws')" = "$(sanitize_slug 'snapshots || aws')" ]
}

@test "concurrency_key: negation is distinguished from plain" {
  a="$(concurrency_key 'snapshots')"
  b="$(concurrency_key '!snapshots')"
  [ "$a" != "$b" ]
}

@test "concurrency_key: whitespace-only differences share a key" {
  a="$(concurrency_key 'snapshots   &&  aws')"
  b="$(concurrency_key 'snapshots && aws')"
  [ "$a" = "$b" ]
}

@test "concurrency_key: two long filters differing past truncation do not collide" {
  base="$(printf 'a%.0s' {1..60})"
  a="$(concurrency_key "${base}alpha")"
  b="$(concurrency_key "${base}omega")"
  [ "$a" != "$b" ]
}

@test "concurrency_key: is safe to interpolate" {
  run concurrency_key 'containsAny {aws, azure} && !non-default'
  [[ "$output" =~ ^[a-z0-9-]+$ ]]
}

@test "concurrency_key: a punctuation-only filter still yields a usable key" {
  run concurrency_key '&& ||'
  [[ "$output" =~ ^[a-z0-9-]+$ ]]
  [ -n "$output" ]
}

@test "concurrency_key: is stable across calls" {
  a="$(concurrency_key 'snapshots && aws')"
  b="$(concurrency_key 'snapshots && aws')"
  [ "$a" = "$b" ]
}

@test "request_identity: two focuses under one label do not collide" {
  a="$(request_identity 'snapshots' 'creates snapshots')"
  b="$(request_identity 'snapshots' 'deletes snapshots')"
  [ "$(concurrency_key "$a")" != "$(concurrency_key "$b")" ]
}

@test "request_identity: focus whitespace remains significant" {
  a="$(request_identity 'snapshots' 'creates snapshots')"
  b="$(request_identity 'snapshots' 'creates  snapshots')"
  [ "$(concurrency_key "$a")" != "$(concurrency_key "$b")" ]
}

@test "request_identity: a typeable label cannot impersonate a focused request" {
  focused="$(request_identity 'snapshots' 'creates snapshots')"
  label="$(request_identity 'snapshots focus-digest-7b53924f' '')"
  [ "$(concurrency_key "$focused")" != "$(concurrency_key "$label")" ]
}

@test "request_identity: different explicit targets do not share a concurrency key" {
  pro="$(request_identity 'private-nodes' '' 'pro')"
  oss="$(request_identity 'private-nodes' '' 'oss')"
  [ "$(concurrency_key "$pro")" != "$(concurrency_key "$oss")" ]
}

@test "request_identity: omitting target preserves the existing identity" {
  [ "$(request_identity 'snapshots' 'creates snapshots' '')" = "$(request_identity 'snapshots' 'creates snapshots')" ]
}

# --- check_name --------------------------------------------------------------

@test "check_name: short filter is shown in full" {
  run check_name "e2e" "snapshots"
  [ "$output" = "e2e: snapshots" ]
}

@test "check_name: preserves meaningful focus whitespace" {
  run check_name "e2e" 'snapshots --focus "creates  snapshots"' 60
  [ "$output" = 'e2e: snapshots --focus "creates  snapshots"' ]
}

@test "check_name: control characters are stripped" {
  run check_name "e2e" "$(printf 'snap\x01shots')"
  [ "$output" = "e2e: snapshots" ]
}

@test "check_name: a long filter is truncated and digested" {
  long="$(printf 'a%.0s' {1..120})"
  run check_name "e2e" "$long"
  [[ "$output" == "e2e: aaa"* ]]
  [[ "$output" == *"... ("* ]]
  [ "${#output}" -lt 90 ]
}

@test "check_name: two different long filters do not collide" {
  a="$(printf 'a%.0s' {1..80})x"
  b="$(printf 'a%.0s' {1..80})y"
  run check_name "e2e" "$a"
  first="$output"
  run check_name "e2e" "$b"
  [ "$first" != "$output" ]
}

# --- resolve_conclusion ------------------------------------------------------

@test "resolve_conclusion: an explicit report conclusion wins" {
  run resolve_conclusion "success" "success" "success"
  [ "$output" = "success" ]
}

@test "resolve_conclusion: neutral is reachable only from the report" {
  run resolve_conclusion "neutral" "success" "success"
  [ "$output" = "neutral" ]
}

@test "resolve_conclusion: a skipped suite after a good build is a failure, not neutral" {
  run resolve_conclusion "" "success" "skipped"
  [ "$output" = "failure" ]
}

@test "resolve_conclusion: an empty report after the job ran is a failure, not cancelled" {
  run resolve_conclusion "" "success" "failure"
  [ "$output" = "failure" ]
}

@test "resolve_conclusion: a build failure is a failure" {
  run resolve_conclusion "" "failure" "skipped"
  [ "$output" = "failure" ]
}

@test "resolve_conclusion: cancelling the whole run reads as cancelled, not failure" {
  run resolve_conclusion "" "cancelled" "skipped"
  [ "$output" = "cancelled" ]
}

@test "resolve_conclusion: a genuinely cancelled suite is cancelled" {
  run resolve_conclusion "" "success" "cancelled"
  [ "$output" = "cancelled" ]
}

# The warning names the rejected value, so it has to be kept out of the
# assertion: `run` merges stderr into $output. Capture stdout on its own.
@test "resolve_conclusion: an unrecognised report conclusion fails closed" {
  result="$(resolve_conclusion "action_required" "success" "success" 2>/dev/null)"
  [ "$result" = "failure" ]
}

# The list is checked word by word. Substring membership passed any adjacent
# slice of it, and the value went to the Checks API verbatim.
@test "resolve_conclusion: a multi-token value is not a member of the list" {
  result="$(resolve_conclusion "success failure" "success" "success" 2>/dev/null)"
  [ "$result" = "failure" ]
}

@test "resolve_conclusion: a trailing slice of the list is rejected too" {
  result="$(resolve_conclusion "neutral cancelled" "success" "success" 2>/dev/null)"
  [ "$result" = "failure" ]
}

@test "resolve_conclusion: rejecting a bad value warns rather than passing it through" {
  warning="$(resolve_conclusion "action_required" "success" "success" 2>&1 >/dev/null)"
  [[ "$warning" == *"::warning::"* ]]
  [[ "$warning" == *"action_required"* ]]
}

@test "resolve_conclusion: skipped is not accepted from the report" {
  result="$(resolve_conclusion "skipped" "success" "success" 2>/dev/null)"
  [ "$result" = "failure" ]
}

@test "resolve_conclusion: every unmapped combination is a failure" {
  for build in success failure skipped; do
    for suite in success failure skipped; do
      run resolve_conclusion "" "$build" "$suite"
      [ "$output" = "failure" ]
    done
  done
}

# --- has_write_permission ----------------------------------------------------
# The fork gate. Values are the legacy base roles the permission API returns.

@test "has_write_permission: write, maintain and admin may run fork code" {
  for permission in write maintain admin; do
    run has_write_permission "$permission"
    [ "$status" -eq 0 ]
  done
}

@test "has_write_permission: triage, read, none and empty may not" {
  for permission in triage read none ""; do
    run has_write_permission "$permission"
    [ "$status" -ne 0 ]
  done
}

@test "has_write_permission: the match is exact and case-sensitive" {
  for permission in WRITE Admin " write" "write " writer; do
    run has_write_permission "$permission"
    [ "$status" -ne 0 ]
  done
}

# --- is_authorized_association -----------------------------------------------

@test "is_authorized_association: an owner may run it" {
  run is_authorized_association "OWNER"
  [ "$status" -eq 0 ]
}

@test "is_authorized_association: an org member may run it" {
  run is_authorized_association "MEMBER"
  [ "$status" -eq 0 ]
}

@test "is_authorized_association: a collaborator may run it" {
  run is_authorized_association "COLLABORATOR"
  [ "$status" -eq 0 ]
}

@test "is_authorized_association: a past contributor may not" {
  run is_authorized_association "CONTRIBUTOR"
  [ "$status" -ne 0 ]
}

@test "is_authorized_association: an outsider may not" {
  run is_authorized_association "NONE"
  [ "$status" -ne 0 ]
}

@test "is_authorized_association: a first-time contributor may not" {
  run is_authorized_association "FIRST_TIME_CONTRIBUTOR"
  [ "$status" -ne 0 ]
}

@test "is_authorized_association: empty is a no, not a default yes" {
  run is_authorized_association ""
  [ "$status" -ne 0 ]
}

@test "is_authorized_association: an unrecognised value is a no" {
  run is_authorized_association "MANNEQUIN"
  [ "$status" -ne 0 ]
}

@test "is_authorized_association: matching is exact, not substring" {
  run is_authorized_association "OWNE"
  [ "$status" -ne 0 ]
}

# --- GitHub App identity -----------------------------------------------------

@test "dispatch_ref_for uses the target branch for forks only" {
  [ "$(dispatch_ref_for true feature main)" = "main" ]
  [ "$(dispatch_ref_for false feature main)" = "feature" ]
}

@test "finishes_with_app needs a finish step that receives the app key" {
  finishes_with_app $'jobs:\n  f:\n    steps:\n      - uses: o/r/.github/actions/comment-triggered-check@v1\n        with:\n          mode: finish\n          app-client-id: i\n          app-private-key: k\n'
  run finishes_with_app $'jobs:\n  f:\n    steps:\n      - uses: o/r/.github/actions/comment-triggered-check@v1\n        with:\n          mode: start\n          app-private-key: k\n'
  [ "$status" -ne 0 ]
  run finishes_with_app $'jobs:\n  f:\n    steps:\n      - uses: o/r/.github/actions/comment-triggered-check@v1\n        with:\n          mode: finish\n'
  [ "$status" -ne 0 ]
  run finishes_with_app 'on: ['
  [ "$status" -ne 0 ]
  run finishes_with_app ''
  [ "$status" -ne 0 ]
}

@test "finishes_with_app needs both credentials, each non-empty" {
  step() { printf 'jobs:\n  f:\n    steps:\n      - uses: o/r/.github/actions/comment-triggered-check@v1\n        with:\n          mode: finish\n%s' "$1"; }
  finishes_with_app "$(step $'          app-client-id: ${{ vars.ID }}\n          app-private-key: ${{ secrets.KEY }}\n')"
  run finishes_with_app "$(step $'          app-private-key: ${{ secrets.KEY }}\n')"
  [ "$status" -ne 0 ]
  run finishes_with_app "$(step $'          app-client-id: ${{ vars.ID }}\n')"
  [ "$status" -ne 0 ]
  run finishes_with_app "$(step $'          app-client-id: \'\'\n          app-private-key: ${{ secrets.KEY }}\n')"
  [ "$status" -ne 0 ]
  run finishes_with_app "$(step $'          app-client-id: ${{ vars.ID }}\n          app-private-key: ""\n')"
  [ "$status" -ne 0 ]
}
