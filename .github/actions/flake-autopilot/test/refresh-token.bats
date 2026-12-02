#!/usr/bin/env bats

SCRIPT="$BATS_TEST_DIRNAME/../refresh-token.sh"

# A fake identity token whose payload says it lives 300 s; curl is stubbed to return it the way the runner does.
setup() {
  export STUB_DIR TOKEN_FILE ACTIONS_ID_TOKEN_REQUEST_URL ACTIONS_ID_TOKEN_REQUEST_TOKEN FAKE_JWT CURL_FAIL
  STUB_DIR="$(mktemp -d)"
  TOKEN_FILE="$STUB_DIR/token"
  ACTIONS_ID_TOKEN_REQUEST_URL="https://runner.invalid/token?api-version=2"
  ACTIONS_ID_TOKEN_REQUEST_TOKEN="request-token"
  payload="$(printf '{"iat":1000,"exp":1300}' | base64 | tr '+/' '-_' | tr -d '=\n')"
  FAKE_JWT="eyJhbGciOiJSUzI1NiJ9.${payload}.c2ln"
  CURL_FAIL=""
  cat > "$STUB_DIR/curl" <<'EOF'
#!/usr/bin/env bash
[[ -n "$CURL_FAIL" ]] && { echo "curl: (22) 500" >&2; exit 22; }
printf '{"value":"%s"}' "$FAKE_JWT"
EOF
  chmod +x "$STUB_DIR/curl"
  export PATH="$STUB_DIR:$PATH"
}

teardown() {
  rm -rf "$STUB_DIR"
}

@test "one pass writes the token file and reports the lifetime" {
  ONCE=true run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(cat "$TOKEN_FILE")" = "$FAKE_JWT" ]
  [[ "$output" == *"identity token valid for 300s; refreshing every 120s"* ]]
}

@test "a failed mint in the one-pass mode exits 1 with a warning" {
  CURL_FAIL=1 ONCE=true run bash "$SCRIPT"
  [ "$status" -eq 1 ]
  [[ "$output" == *"::warning::identity token refresh failed"* ]]
  [ ! -e "$TOKEN_FILE" ]
}

@test "the token file is private and the loop records its pid" {
  ONCE=true run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(ls -l "$TOKEN_FILE" | cut -c1-10)" = "-rw-------" ]
  [[ "$(cat "$TOKEN_FILE.pid")" =~ ^[0-9]+$ ]]
  [[ "$output" == *"::add-mask::$FAKE_JWT"* ]]
}

@test "a token whose claims cannot be read still lands in the file, with a warning" {
  FAKE_JWT="eyJhbGciOiJSUzI1NiJ9.bm90LWpzb24.c2ln"
  ONCE=true run bash "$SCRIPT"
  [ "$status" -eq 0 ]
  [ "$(cat "$TOKEN_FILE")" = "$FAKE_JWT" ]
  [[ "$output" == *"::warning::identity token lifetime could not be read"* ]]
  [[ "$output" == *"refreshing every 30s"* ]]
}

@test "the loop never writes the token to its output, which lands in a log file and later in the job log" {
  # fd 3 is bats's own; a background process that inherits it makes bats wait for it, so close it and kill the sleep too.
  bash "$SCRIPT" >"$STUB_DIR/loop.log" 2>&1 3>&- </dev/null &
  loop=$!
  for _ in $(seq 1 100); do [ -s "$TOKEN_FILE" ] && grep -q "identity token valid for" "$STUB_DIR/loop.log" && break; sleep 0.1; done
  pkill -P "$loop" 2>/dev/null || true
  kill "$loop" 2>/dev/null || true
  wait "$loop" 2>/dev/null || true
  [ "$(cat "$TOKEN_FILE")" = "$FAKE_JWT" ]
  if grep -q "$FAKE_JWT" "$STUB_DIR/loop.log"; then false; fi
  grep -q "identity token valid for 300s; refreshing every 120s" "$STUB_DIR/loop.log"
}
