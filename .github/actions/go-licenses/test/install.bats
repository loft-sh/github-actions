#!/usr/bin/env bats
# Tests for install.sh
#
# Stubs `go` so we can assert on the module path without downloading
# go-licenses.

SCRIPT="$BATS_TEST_DIRNAME/../install.sh"
ACTION="$BATS_TEST_DIRNAME/../action.yml"

setup() {
  MOCK_DIR=$(mktemp -d)
  export MOCK_DIR
  export GO_ARGS_FILE="$MOCK_DIR/go_args"

  cat > "$MOCK_DIR/go" <<'MOCK'
#!/usr/bin/env bash
printf '%s\n' "$@" > "$GO_ARGS_FILE"
exit "${GO_EXIT_CODE:-0}"
MOCK
  chmod +x "$MOCK_DIR/go"

  export PATH="$MOCK_DIR:$PATH"
}

teardown() {
  rm -rf "$MOCK_DIR"
}

@test "fails with an empty GO_LICENSES_VERSION" {
  GO_LICENSES_VERSION= run bash "$SCRIPT"
  [ "$status" -ne 0 ]
  [[ "$output" == *"GO_LICENSES_VERSION"* ]]
}

@test "installs a v1 version from the unsuffixed module path" {
  GO_LICENSES_VERSION=v1.6.0 run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(cat "$GO_ARGS_FILE")" = "install
github.com/google/go-licenses@v1.6.0" ]
}

@test "installs a v2 version from the /v2 module path" {
  GO_LICENSES_VERSION=v2.0.1 run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(cat "$GO_ARGS_FILE")" = "install
github.com/google/go-licenses/v2@v2.0.1" ]
}

@test "installs a v2 prerelease from the /v2 module path" {
  GO_LICENSES_VERSION=v2.0.0-alpha.1 run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(cat "$GO_ARGS_FILE")" = "install
github.com/google/go-licenses/v2@v2.0.0-alpha.1" ]
}

@test "installs latest from the unsuffixed module path" {
  GO_LICENSES_VERSION=latest run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(cat "$GO_ARGS_FILE")" = "install
github.com/google/go-licenses@latest" ]
}

@test "fails when go install fails" {
  GO_LICENSES_VERSION=v2.0.1 GO_EXIT_CODE=1 run bash "$SCRIPT"
  [ "$status" -ne 0 ]
}

@test "install.sh is executable" {
  [ -x "$SCRIPT" ]
}

@test "the action's install step runs install.sh with the go-licenses-version input" {
  run grep -A4 '^    - name: Install go-licenses' "$ACTION"
  [ "$status" -eq 0 ]
  [[ "$output" == *'GO_LICENSES_VERSION: ${{ inputs.go-licenses-version }}'* ]]
  [[ "$output" == *'run: ${{ github.action_path }}/install.sh'* ]]
}
