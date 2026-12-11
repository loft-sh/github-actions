#!/usr/bin/env bats
# Tests for run.sh
#
# gh is replaced by a stub on PATH that serves fixtures from $ROOT and records
# every POST, and the lifecycle document is a local file:// URL, so the suite is
# hermetic. TODAY is pinned so the end-of-support math is deterministic.

setup() {
  ROOT=$(mktemp -d)
  export ROOT
  SCRIPT="$BATS_TEST_DIRNAME/../run.sh"
  export GITHUB_OUTPUT="$ROOT/output"
  export GITHUB_STEP_SUMMARY="$ROOT/summary"
  : >"$GITHUB_OUTPUT"

  mkdir -p "$ROOT/bin"
  cat >"$ROOT/bin/gh" <<'STUB'
#!/usr/bin/env bash
# gh api stub: pulls/<n>, pulls/<n>/files, branches/<b>, POST issues/<n>/labels
echo "$*" >>"$ROOT/gh.log"
args="$*"
case "$args" in
  *"-X POST"*"/labels"*)
    [ -f "$ROOT/post.fail" ] && { echo "HTTP 403: Resource not accessible by integration" >&2; exit 1; }
    cat >>"$ROOT/posted.json"
    ;;
  *"/files"*)
    [ -f "$ROOT/files.fail" ] && exit 1
    cat "$ROOT/files.txt"
    ;;
  *"/branches/"*)
    branch="${args#*/branches/}"; branch="${branch%% *}"
    if grep -Fxq -- "$branch" "$ROOT/branches.txt"; then exit 0; fi
    echo "gh: Not Found (HTTP 404)" >&2; exit 1
    ;;
  *"/pulls/"*)
    [ -f "$ROOT/pr.fail" ] && exit 1
    cat "$ROOT/pr.json"
    ;;
  *) echo "unexpected gh call: $args" >&2; exit 2 ;;
esac
STUB
  chmod +x "$ROOT/bin/gh"
  export PATH="$ROOT/bin:$PATH"

  # Mirrors the platform document on 2026-12-11: 5.0 to 4.10 active, 4.9 and
  # 4.8 security-only, 4.7 and older end of life.
  export LIFECYCLE_URL="file://$ROOT/lifecycle.json"
  cat >"$ROOT/lifecycle.json" <<'JSON'
{"product":"platform","versions":[
  {"version":"5.0.0","status":"active","eosDate":"2027-05-18","eolDate":"2027-08-18"},
  {"version":"4.12.0","status":"active","eosDate":"2027-10-15","eolDate":"2028-04-15"},
  {"version":"4.11.0","status":"active","eosDate":"2027-01-22","eolDate":"2027-04-22"},
  {"version":"4.10.0","status":"active","eosDate":"2026-12-15","eolDate":"2027-03-15"},
  {"version":"4.9.0","status":"eos","eosDate":"2026-10-29","eolDate":"2027-01-29"},
  {"version":"4.8.0","status":"eos","eosDate":"2026-09-16","eolDate":"2026-12-16"},
  {"version":"4.7.0","status":"eol","eosDate":"2026-08-18","eolDate":"2026-11-18"}
]}
JSON
  printf '%s\n' release-5.0 release-4.12 release-4.11 release-4.10 release-4.9 release-4.8 release-4.7 >"$ROOT/branches.txt"
  printf '%s\n' pkg/foo.go >"$ROOT/files.txt"

  export TODAY="2026-12-11"
  export REPO="loft-sh/loft-enterprise"
  export PR_NUMBER="9422"
  export LABEL_PATTERN="backport-to-release-{line}"
  pr "fix: something" ""
}

teardown() { rm -rf "$ROOT"; }

# pr <title> <comma-separated labels> [base] [state] [user type]
pr() {
  local labels
  labels=$(jq -nc --arg s "$2" '$s | split(",") | map(select(length > 0)) | map({name: .})')
  jq -n --arg title "$1" --argjson labels "$labels" --arg base "${3:-main}" \
    --arg state "${4:-open}" --arg type "${5:-User}" \
    '{title: $title, state: $state, labels: $labels, user: {type: $type},
      base: {ref: $base, repo: {default_branch: "main"}}}' >"$ROOT/pr.json"
}

out() { grep "^$1=" "$GITHUB_OUTPUT" | tail -n1 | cut -d= -f2-; }
posted() { jq -c '.labels' "$ROOT/posted.json"; }

ALL='["backport-to-release-5.0","backport-to-release-4.12","backport-to-release-4.11","backport-to-release-4.10","backport-to-release-4.9","backport-to-release-4.8"]'

@test "a ci( title gets one label per supported line, security-only included, newest first" {
  pr "ci(e2e): build the platform image natively per arch" ""
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(posted)" = "$ALL" ]
  [ "$(out labels-added)" = "$ALL" ]
  [ "$(out is-ci)" = "true" ]
  [ "$(out lines)" = '["5.0","4.12","4.11","4.10","4.9","4.8"]' ]
}

@test "fix(ci) and ci: titles count as CI" {
  for title in "fix(ci): raise inotify limits" "ci: pin runner" "CI(e2e): upper case"; do
    rm -f "$ROOT/posted.json"; : >"$GITHUB_OUTPUT"
    pr "$title" ""
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [ "$(posted)" = "$ALL" ]
  done
}

@test "a change under e2e/setup/ makes it a CI pull request whatever the title" {
  printf '%s\n' pkg/foo.go e2e/setup/nico/setup.sh >"$ROOT/files.txt"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(posted)" = "$ALL" ]
  [[ "$output" == *"it changes e2e/setup/nico/setup.sh"* ]]
}

@test "a change under .github/ makes it a CI pull request" {
  printf '%s\n' .github/workflows/e2e.yaml >"$ROOT/files.txt"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(posted)" = "$ALL" ]
}

@test "a non-CI pull request gets no label and stays green" {
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ ! -f "$ROOT/posted.json" ]
  [ "$(out is-ci)" = "false" ]
  [ "$(out labels-added)" = "[]" ]
  [[ "$output" == *"not a CI pull request"* ]]
}

@test "a title that only mentions ci is not a CI pull request" {
  pr "feat: add ci-friendly flag" ""
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ ! -f "$ROOT/posted.json" ]
}

@test "a re-run adds only the missing labels" {
  pr "ci: pin runner" "backport-to-release-5.0,backport-to-release-4.8,kind/bug"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(posted)" = '["backport-to-release-4.12","backport-to-release-4.11","backport-to-release-4.10","backport-to-release-4.9"]' ]
}

@test "a fully labelled pull request is a no-op" {
  pr "ci: pin runner" "backport-to-release-5.0,backport-to-release-4.12,backport-to-release-4.11,backport-to-release-4.10,backport-to-release-4.9,backport-to-release-4.8"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ ! -f "$ROOT/posted.json" ]
  [ "$(out labels-added)" = "[]" ]
  run grep -q -- "-X POST" "$ROOT/gh.log"
  [ "$status" -eq 1 ]
}

@test "include-security-only=false leaves out lines past end of support" {
  pr "ci: pin runner" ""
  INCLUDE_SECURITY_ONLY=false run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(posted)" = '["backport-to-release-5.0","backport-to-release-4.12","backport-to-release-4.11","backport-to-release-4.10"]' ]
}

@test "an end-of-life line is never labelled even when its branch exists" {
  pr "ci: pin runner" ""
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [[ "$(posted)" != *"4.7"* ]]
}

@test "a supported line without a release branch is skipped with a notice" {
  pr "ci: pin runner" ""
  printf '%s\n' release-5.0 release-4.12 release-4.11 release-4.10 release-4.9 >"$ROOT/branches.txt"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [[ "$(posted)" != *"4.8"* ]]
  [[ "$output" == *"::notice::"*"no branch release-4.8"* ]]
}

@test "vcluster-pro label format maps to v<line> branches" {
  export REPO="loft-sh/vcluster-pro" LABEL_PATTERN="backport-to-v{line}"
  cat >"$ROOT/lifecycle.json" <<'JSON'
{"versions":[
  {"version":"0.38.0","status":"active","eosDate":"2027-05-18","eolDate":"2027-08-18"},
  {"version":"0.37.0","status":"active","eosDate":"2027-10-15","eolDate":"2028-04-15"},
  {"version":"0.36.0","status":"eos","eosDate":"2026-10-22","eolDate":"2027-01-22"},
  {"version":"0.34.0","status":"eol","eosDate":"2026-07-29","eolDate":"2026-10-29"}
]}
JSON
  printf '%s\n' v0.38 v0.37 v0.36 v0.34 >"$ROOT/branches.txt"
  pr "ci: pin runner" ""
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(posted)" = '["backport-to-v0.38","backport-to-v0.37","backport-to-v0.36"]' ]
}

@test "an unreachable lifecycle document warns with a remedy and stays green" {
  export LIFECYCLE_URL="file://$ROOT/missing.json"
  pr "ci: pin runner" ""
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ ! -f "$ROOT/posted.json" ]
  [[ "$output" == *"::warning::"*"could not read release lines"*"Remedy"* ]]
  [ "$(out is-ci)" = "true" ]
}

@test "one unreadable lifecycle entry rejects the whole document" {
  cat >"$ROOT/lifecycle.json" <<'JSON'
{"versions":[
  {"version":"5.0.0","eosDate":"2027-05-18","eolDate":"2027-08-18"},
  {"version":"4.12.0","eosDate":"2027-10-15","eolDate":null}
]}
JSON
  pr "ci: pin runner" ""
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ ! -f "$ROOT/posted.json" ]
  [[ "$output" == *"::warning::"*"not readable"* ]]
}

@test "a non-JSON lifecycle response warns and stays green" {
  echo "<html>maintenance</html>" >"$ROOT/lifecycle.json"
  pr "ci: pin runner" ""
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ ! -f "$ROOT/posted.json" ]
  [[ "$output" == *"::warning::"* ]]
}

@test "a pull request into a release branch is not a backport source" {
  pr "ci: pin runner" "" release-4.12
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ ! -f "$ROOT/posted.json" ]
  [[ "$output" == *"not the default branch"* ]]
}

@test "a closed pull request is left alone" {
  pr "ci: pin runner" "" main closed
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ ! -f "$ROOT/posted.json" ]
}

@test "the skip label opts a pull request out" {
  pr "ci: pin runner" "no-ci-backport"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ ! -f "$ROOT/posted.json" ]
  [[ "$output" == *"no-ci-backport"* ]]
}

@test "bot pull requests are skipped unless include-bot-authors is true" {
  pr "chore(deps): update github-actions" "" main open Bot
  printf '%s\n' .github/workflows/e2e.yaml >"$ROOT/files.txt"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ ! -f "$ROOT/posted.json" ]
  INCLUDE_BOT_AUTHORS=true run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(posted)" = "$ALL" ]
}

@test "a failed pull request read warns and stays green" {
  touch "$ROOT/pr.fail"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [[ "$output" == *"::warning::"*"could not read loft-sh/loft-enterprise#9422"* ]]
}

@test "a failed file listing warns and stays green" {
  touch "$ROOT/files.fail"
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ ! -f "$ROOT/posted.json" ]
  [[ "$output" == *"::warning::"*"could not list the files"* ]]
}

@test "a refused label write warns with the permission remedy and stays green" {
  touch "$ROOT/post.fail"
  pr "ci: pin runner" ""
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [[ "$output" == *"::warning::"*"pull-requests: write"* ]]
  [ "$(out labels-added)" = "[]" ]
}

@test "a label pattern without {line} warns and stays green" {
  pr "ci: pin runner" ""
  LABEL_PATTERN="backport-to-release" run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ ! -f "$ROOT/posted.json" ]
  [[ "$output" == *"no {line} placeholder"* ]]
}

@test "an explicit branch-pattern overrides the derived branch" {
  pr "ci: pin runner" ""
  printf '%s\n' rel/5.0 >"$ROOT/branches.txt"
  BRANCH_PATTERN="rel/{line}" run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(posted)" = '["backport-to-release-5.0"]' ]
}
