#!/usr/bin/env bash
# A stand-in for a repository's flake lint, with the contract verify_fix.lint relies on: the PR diff on stdin, one
# line per finding as `::error::flake-lint: <file>: <rule>`, exit 1 when any, else `flake-lint: clean` and exit 0.
set -euo pipefail
awk '
  /^\+\+\+ b\// { file = substr($0, 7) }
  /^\+/ && !/^\+\+\+/ && /time\.Sleep\(/ { print "::error::flake-lint: " file ": a fixed delay added"; fails = 1 }
  END { if (fails) exit 1; print "flake-lint: clean" }
'
