#!/usr/bin/env bash
set -euo pipefail

version=1.7.12
archive="actionlint_${version}_linux_amd64.tar.gz"
# From the upstream actionlint release checksum file.
sha256=8aca8db96f1b94770f1b0d72b6dddcb1ebb8123cb3712530b08cc387b349a3d8

lint_dir=$(mktemp -d)
trap 'rm -rf -- "$lint_dir"' EXIT

curl --fail --silent --show-error --location --retry 3 \
  --output "$lint_dir/$archive" \
  "https://github.com/rhysd/actionlint/releases/download/v${version}/${archive}"
printf '%s  %s\n' "$sha256" "$lint_dir/$archive" | sha256sum --check
tar -xzf "$lint_dir/$archive" -C "$lint_dir" actionlint

# Keep both script linters enabled, as in the upstream Docker action.
shellcheck_bin=$(command -v shellcheck)
python3 -m venv "$lint_dir/venv"
"$lint_dir/venv/bin/python" -m pip --disable-pip-version-check install pyflakes==3.4.0
"$lint_dir/actionlint" -color -shellcheck "$shellcheck_bin" -pyflakes "$lint_dir/venv/bin/pyflakes"
