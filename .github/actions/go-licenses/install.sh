#!/usr/bin/env bash
set -euo pipefail

# Installs go-licenses at GO_LICENSES_VERSION. From v2 on, the module path
# ends in the major version (github.com/google/go-licenses/v2), and
# `go install` rejects the unsuffixed path for those versions.
#
# Required environment:
#   GO_LICENSES_VERSION  A go-licenses version, e.g. v1.6.0 or v2.0.1.

version="${GO_LICENSES_VERSION:?GO_LICENSES_VERSION is required}"

module="github.com/google/go-licenses"
major="${version#v}"
major="${major%%.*}"
if [[ "${major}" =~ ^[0-9]+$ ]] && (( major >= 2 )); then
  module="${module}/v${major}"
fi

go install "${module}@${version}"
