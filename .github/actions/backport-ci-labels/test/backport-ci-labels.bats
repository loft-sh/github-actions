#!/usr/bin/env bats

SCRIPT="$BATS_TEST_DIRNAME/../src/backport-ci-labels.sh"

setup() {
  export TEST_DIR="$BATS_TEST_TMPDIR/test"
  export FIXTURES="$TEST_DIR/fixtures"
  mkdir -p "$TEST_DIR/bin" "$FIXTURES"
  export GITHUB_OUTPUT="$TEST_DIR/output"
  export GITHUB_STEP_SUMMARY="$TEST_DIR/summary"
  export GH_CALLS="$TEST_DIR/gh-calls"
  export CURL_CALLS="$TEST_DIR/curl-calls"
  : > "$GITHUB_OUTPUT"
  : > "$GITHUB_STEP_SUMMARY"
  : > "$GH_CALLS"
  : > "$CURL_CALLS"
  : > "$FIXTURES/files.txt"

  # gh stub: answers the four API calls the script makes from fixtures.
  cat > "$TEST_DIR/bin/gh" <<'SCRIPT'
#!/usr/bin/env bash
set -uo pipefail
echo "$*" >> "$GH_CALLS"
args="$*"
case "$args" in
  *"-X POST"*)
    if [ -n "${GH_FAIL_POST:-}" ]; then echo "HTTP 403: Resource not accessible by integration" >&2; exit 1; fi
    echo '[]'
    ;;
  *"/files"*)
    if [ -n "${GH_FAIL_FILES:-}" ]; then echo "HTTP 502: Bad Gateway" >&2; exit 1; fi
    cat "$FIXTURES/files.txt"
    ;;
  *"git/matching-refs/heads/"*)
    if [ -n "${GH_FAIL_REFS:-}" ]; then echo "HTTP 500: Server Error" >&2; exit 1; fi
    prefix="${args#*git/matching-refs/heads/}"
    prefix="${prefix%% *}"
    while IFS= read -r branch; do
      if [ -n "$branch" ] && [[ "$branch" == "$prefix"* ]]; then
        echo "refs/heads/$branch"
      fi
    done < "$FIXTURES/branches.txt"
    ;;
  *"/pulls/"*)
    if [ -n "${GH_FAIL_PR:-}" ]; then echo "HTTP 404: Not Found" >&2; exit 1; fi
    cat "$FIXTURES/pr.json"
    ;;
  *)
    echo "unexpected gh call: $args" >&2
    exit 1
    ;;
esac
exit 0
SCRIPT

  cat > "$TEST_DIR/bin/curl" <<'SCRIPT'
#!/usr/bin/env bash
echo "$*" >> "$CURL_CALLS"
if [ -n "${CURL_FAIL:-}" ]; then
  echo "curl: (22) The requested URL returned error: 503" >&2
  exit 22
fi
cat "$FIXTURES/lifecycle.json"
SCRIPT
  chmod +x "$TEST_DIR/bin/gh" "$TEST_DIR/bin/curl"
  export PATH="$TEST_DIR/bin:$PATH"

  export INPUT_REPOSITORY='loft-sh/loft-enterprise'
  export INPUT_PR_NUMBER='9422'
  export INPUT_LABEL_PATTERN='backport-to-release-{version}'
  export INPUT_LIFECYCLE_URL='https://www.vcluster.com/docs/api/lifecycle/platform.json'
  export INPUT_PATHS='.github/,e2e/setup/'
  export INPUT_IGNORE_AUTHORS='renovate[bot],dependabot[bot]'
  export INPUT_OPT_OUT_LABEL='skip-auto-backport'
  export INPUT_INCLUDE_EOS='false'
  export INPUT_DRY_RUN='false'
  export TODAY='2026-12-11'

  # Platform lifecycle shaped like platform.json on 2026-12-11, plus a 5.1 line
  # that is active in the docs but has no release branch yet.
  cat > "$FIXTURES/lifecycle.json" <<'JSON'
{
  "product": "Platform",
  "versions": [
    {"version": "5.1.0", "status": "active", "eosDate": "2027-07-01", "eolDate": "2027-10-01"},
    {"version": "5.0.0", "status": "active", "eosDate": "2027-05-18", "eolDate": "2027-08-18"},
    {"version": "4.12.0", "status": "active", "eosDate": "2027-10-15", "eolDate": "2028-04-15", "lts": true},
    {"version": "4.11.0", "status": "active", "eosDate": "2027-01-22", "eolDate": "2027-04-22"},
    {"version": "4.10.0", "status": "active", "eosDate": "2026-12-15", "eolDate": "2027-03-15"},
    {"version": "4.9.0", "status": "eos", "eosDate": "2026-10-29", "eolDate": "2027-01-29"},
    {"version": "4.8.0", "status": "eos", "eosDate": "2026-09-16", "eolDate": "2026-12-16"},
    {"version": "4.7.0", "status": "eol", "eosDate": "2026-08-18", "eolDate": "2026-11-18"}
  ]
}
JSON
  # release-5.10 exists so a prefix match on release-5.1 must not count.
  printf '%s\n' release-5.10 release-5.0 release-4.12 release-4.11 release-4.10 release-4.9 release-4.8 release-4.7 > "$FIXTURES/branches.txt"

  make_pr 'ci(e2e): build the platform image natively per arch'
}

# make_pr <title> [labels-json] [base] [author] [state]
make_pr() {
  jq -n --arg title "$1" --argjson labels "${2:-[]}" --arg base "${3:-main}" \
    --arg author "${4:-someone}" --arg state "${5:-open}" '{
      number: 9422, state: $state, title: $title,
      user: {login: $author},
      labels: [$labels[] | {name: .}],
      base: {ref: $base, repo: {default_branch: "main"}}
    }' > "$FIXTURES/pr.json"
}

output_value() {
  grep "^$1=" "$GITHUB_OUTPUT" | tail -1 | cut -d= -f2-
}

post_calls() {
  grep -- '-X POST' "$GH_CALLS" || true
}

@test "a ci( title gets one label per active line with a cut branch" {
  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [ "$(output_value ci-pr)" = "true" ]
  [ "$(output_value labels)" = '["backport-to-release-5.0","backport-to-release-4.12","backport-to-release-4.11","backport-to-release-4.10"]' ]
  [ "$(output_value added)" = "$(output_value labels)" ]
  [ "$(post_calls)" = "api -X POST repos/loft-sh/loft-enterprise/issues/9422/labels -f labels[]=backport-to-release-5.0 -f labels[]=backport-to-release-4.12 -f labels[]=backport-to-release-4.11 -f labels[]=backport-to-release-4.10" ]
  [[ "$output" == *"Skipping backport-to-release-5.1: branch release-5.1 is not cut yet"* ]]
  # A title match needs no file listing.
  ! grep -q '/files' "$GH_CALLS"
  grep -q 'Added backport-to-release-5.0' "$GITHUB_STEP_SUMMARY"
}

@test "security-only and end-of-life lines are left out by default" {
  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [[ "$(output_value labels)" != *"4.9"* ]]
  [[ "$(output_value labels)" != *"4.8"* ]]
  [[ "$(output_value labels)" != *"4.7"* ]]
}

@test "ci: and fix(ci) titles count as CI pull requests" {
  for title in 'ci: raise inotify limits' 'fix(ci): pin the runner image' 'CI(e2e): upper case'; do
    : > "$GH_CALLS"
    make_pr "$title"
    run bash "$SCRIPT"
    [ "$status" -eq 0 ]
    [ -n "$(post_calls)" ]
  done
}

@test "a pull request touching e2e/setup/ is a CI pull request whatever its title" {
  make_pr 'feat(e2e): nico setup for ubuntu 26.04'
  printf '%s\n' pkg/foo.go e2e/setup/nico/install.sh > "$FIXTURES/files.txt"

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [ "$(output_value ci-pr)" = "true" ]
  [[ "$output" == *"it changes e2e/setup/nico/install.sh, under e2e/setup/"* ]]
  [ -n "$(post_calls)" ]
}

@test "a pull request touching .github/ is a CI pull request" {
  make_pr 'chore: tidy'
  printf '%s\n' .github/workflows/e2e.yaml > "$FIXTURES/files.txt"

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [ -n "$(post_calls)" ]
}

@test "a non-CI pull request gets no label and never reads the lifecycle" {
  make_pr 'feat(ui): new dashboard'
  printf '%s\n' ui/src/app.tsx docs/github-notes.md > "$FIXTURES/files.txt"

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [ "$(output_value ci-pr)" = "false" ]
  [ "$(output_value labels)" = "[]" ]
  [ -z "$(post_calls)" ]
  [ ! -s "$CURL_CALLS" ]
  [[ "$output" == *"is not a CI pull request"* ]]
}

@test "a re-run on a fully labelled pull request is a no-op" {
  make_pr 'ci(e2e): x' '["backport-to-release-5.0","backport-to-release-4.12","backport-to-release-4.11","backport-to-release-4.10","kind/bug"]'

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [ -z "$(post_calls)" ]
  [ "$(output_value added)" = "[]" ]
  [[ "$output" == *"already carries every backport label"* ]]
}

@test "only the missing labels are added" {
  make_pr 'ci(e2e): x' '["backport-to-release-5.0","backport-to-release-4.11"]'

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [ "$(post_calls)" = "api -X POST repos/loft-sh/loft-enterprise/issues/9422/labels -f labels[]=backport-to-release-4.12 -f labels[]=backport-to-release-4.10" ]
  [ "$(output_value added)" = '["backport-to-release-4.12","backport-to-release-4.10"]' ]
}

@test "an unreadable lifecycle source warns and stays green" {
  export CURL_FAIL=1

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [[ "$output" == *"::warning::Could not read the release lines from https://www.vcluster.com/docs/api/lifecycle/platform.json"* ]]
  [[ "$output" == *"Add the backport-to-* labels by hand"* ]]
  [ -z "$(post_calls)" ]
  [ "$(output_value ci-pr)" = "true" ]
  [ "$(output_value labels)" = "[]" ]
}

@test "a lifecycle source in another format warns and stays green" {
  echo '<html>maintenance</html>' > "$FIXTURES/lifecycle.json"

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [[ "$output" == *"::warning::The release-line source"*"is not in the lifecycle format"* ]]
  [ -z "$(post_calls)" ]
}

@test "a lifecycle with no active line warns and stays green" {
  echo '{"versions":[{"version":"4.7.0","status":"eol","eolDate":"2026-11-18"}]}' > "$FIXTURES/lifecycle.json"

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [[ "$output" == *"::warning::"*"lists no active release line"* ]]
  [ -z "$(post_calls)" ]
}

@test "dates win over a stale status, and include-eos adds security-only lines" {
  export TODAY='2026-12-16'

  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(output_value labels)" = '["backport-to-release-5.0","backport-to-release-4.12","backport-to-release-4.11"]' ]

  : > "$GITHUB_OUTPUT"
  export INPUT_INCLUDE_EOS='true'
  run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  # 4.10 passed end of support on 2026-12-15 and 4.9 is eos; 4.8 reached end of life on 2026-12-16.
  [ "$(output_value labels)" = '["backport-to-release-5.0","backport-to-release-4.12","backport-to-release-4.11","backport-to-release-4.10","backport-to-release-4.9"]' ]
}

@test "vcluster-pro label pattern maps to v<major>.<minor> branches" {
  export INPUT_REPOSITORY='loft-sh/vcluster-pro'
  export INPUT_LABEL_PATTERN='backport-to-v{version}'
  export INPUT_LIFECYCLE_URL='https://www.vcluster.com/docs/api/lifecycle/vcluster.json'
  cat > "$FIXTURES/lifecycle.json" <<'JSON'
{"versions":[
  {"version":"0.38.0","status":"active","eosDate":"2027-05-18","eolDate":"2027-08-18"},
  {"version":"0.37.0","status":"active","eosDate":"2027-10-15","eolDate":"2028-04-15"},
  {"version":"0.36.0","status":"eos","eosDate":"2026-10-22","eolDate":"2027-01-22"}
]}
JSON
  printf '%s\n' v0.38 v0.37 v0.36 > "$FIXTURES/branches.txt"

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [ "$(output_value labels)" = '["backport-to-v0.38","backport-to-v0.37"]' ]
  grep -q 'repos/loft-sh/vcluster-pro/git/matching-refs/heads/v0.38' "$GH_CALLS"
}

@test "dry run reads everything and adds nothing" {
  export INPUT_DRY_RUN='true'

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [ -z "$(post_calls)" ]
  [ "$(output_value labels)" = '["backport-to-release-5.0","backport-to-release-4.12","backport-to-release-4.11","backport-to-release-4.10"]' ]
  [ "$(output_value added)" = "[]" ]
  [[ "$output" == *"Dry run: would add backport-to-release-5.0,backport-to-release-4.12"* ]]
}

@test "a pull request into a release branch is left alone" {
  make_pr 'ci(e2e): x' '[]' 'release-4.12'

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [ -z "$(post_calls)" ]
  [ ! -s "$CURL_CALLS" ]
  [[ "$output" == *"targets release-4.12, not the default branch main"* ]]
}

@test "a closed pull request is left alone" {
  make_pr 'ci(e2e): x' '[]' 'main' 'someone' 'closed'

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [ -z "$(post_calls)" ]
}

@test "Renovate pull requests are skipped" {
  make_pr 'chore(deps): update github-actions' '[]' 'main' 'renovate[bot]'
  printf '%s\n' .github/workflows/e2e.yaml > "$FIXTURES/files.txt"

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [ -z "$(post_calls)" ]
  [[ "$output" == *"is in ignore-authors"* ]]
}

@test "the opt-out label turns the job off for one pull request" {
  make_pr 'ci(e2e): x' '["skip-auto-backport"]'

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [ -z "$(post_calls)" ]
  [[ "$output" == *"carries skip-auto-backport"* ]]
}

@test "an unreadable pull request warns and stays green" {
  export GH_FAIL_PR=1

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [[ "$output" == *"::warning::Could not read loft-sh/loft-enterprise#9422 (HTTP 404: Not Found"* ]]
  [ "$(output_value ci-pr)" = "false" ]
}

@test "an unreadable file list warns and stays green" {
  make_pr 'feat: x'
  export GH_FAIL_FILES=1

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [[ "$output" == *"::warning::Could not list the files"* ]]
  [ -z "$(post_calls)" ]
}

@test "a failed branch check keeps the label rather than dropping the fix" {
  export GH_FAIL_REFS=1

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [[ "$output" == *"::warning::Could not check whether release-5.0 exists"* ]]
  [[ "$(output_value labels)" == *"backport-to-release-5.1"* ]]
}

@test "a failed label write warns and stays green" {
  export GH_FAIL_POST=1

  run bash "$SCRIPT"

  [ "$status" -eq 0 ]
  [[ "$output" == *"::warning::Could not add backport-to-release-5.0"*"pull-requests: write"* ]]
  [ "$(output_value added)" = "[]" ]
}

@test "an invalid label pattern is a configuration error" {
  export INPUT_LABEL_PATTERN='release-{version}'

  run bash "$SCRIPT"

  [ "$status" -eq 1 ]
  [[ "$output" == *"::error::label-pattern must start with backport-to-"* ]]
  [ ! -s "$GH_CALLS" ]
}

@test "an invalid pr-number is a configuration error" {
  export INPUT_PR_NUMBER='abc'

  run bash "$SCRIPT"

  [ "$status" -eq 1 ]
  [ ! -s "$GH_CALLS" ]
}
