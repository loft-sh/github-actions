# govulncheck

Scans a Go module for known vulnerabilities using [govulncheck](https://pkg.go.dev/golang.org/x/vuln/cmd/govulncheck).

On scheduled runs, posts a Slack notification via `ci-test-notify` when vulnerabilities are found or the scan could not run. The scan always marks the job failed on vulnerabilities — the Slack notification is a side channel, not a gate.

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|        INPUT        |  TYPE  | REQUIRED |         DEFAULT          |                                                                                      DESCRIPTION                                                                                      |
|---------------------|--------|----------|--------------------------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
|   gh-access-token   | string |  false   |                          |                                                  PAT with access to private loft-sh <br>repos. Required when `private-repo: true`.                                                    |
|   go-version-file   | string |  false   |                          |                                    Path to go.mod (or go.work) passed to <br>actions/setup-go. Defaults to the go.mod in <br>`working-directory`.                                     |
|      goprivate      | string |  false   | `"github.com/loft-sh/*"` |                                                           Value of the GOPRIVATE env var <br>when `private-repo` is true.                                                             |
| govulncheck-version | string |  false   |        `"latest"`        |                                                               Version of golang.org/x/vuln/cmd/govulncheck to install.                                                                |
|       notify        | string |  false   |         `"true"`         |               Send a Slack notification on vulnerabilities, <br>or when the scan could not <br>run. Only fires on `schedule` events <br>— PR/manual runs never notify.                |
|    private-repo     | string |  false   |        `"false"`         | When true, configures a `git` credential <br>helper for github.com with `gh-access-token` and <br>sets `GOPRIVATE=github.com/loft-sh/*` so the scan can <br>resolve private modules.  |
|     scan-paths      | string |  false   |        `"./..."`         |                                                     Space-separated Go package patterns to scan. <br>Example: `./... ./cmd/...`.                                                      |
|  slack-webhook-url  | string |  false   |                          |                         Slack incoming webhook URL for the <br>ci-test-notify action. Required when `notify: true` and <br>the workflow runs on `schedule`.                           |
|      test-flag      | string |  false   |         `"true"`         |                                                            Pass `-test` to govulncheck (include test files in the scan).                                                              |
|      test-name      | string |  false   |     `"govulncheck"`      |                                                                 Slack notification header (passed to ci-test-notify).                                                                 |
|  working-directory  | string |  false   |          `"."`           |                                                       Directory of the Go module to <br>scan, relative to the repository root.                                                        |

<!-- AUTO-DOC-INPUT:END -->

## Usage

Public repo, weekly schedule:

```yaml
name: govulncheck

on:
  schedule:
    - cron: "0 12 * * 1"
  workflow_dispatch:
  pull_request:
    paths:
      - ".github/workflows/govulncheck.yaml"

jobs:
  scan:
    runs-on: ubuntu-latest
    if: github.repository_owner == 'loft-sh'
    permissions:
      contents: read
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd # v6.0.2
        with:
          persist-credentials: false
      - uses: loft-sh/github-actions/.github/actions/govulncheck@govulncheck/v1
        with:
          slack-webhook-url: ${{ secrets.SLACK_WEBHOOK_URL_CI_TESTS_ALERTS }}
```

Private repo depending on `github.com/loft-sh/*`:

```yaml
jobs:
  scan:
    runs-on: ubuntu-latest
    if: github.repository_owner == 'loft-sh'
    permissions:
      contents: read
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@de0fac2e4500dabe0009e67214ff5f5447ce83dd # v6.0.2
        with:
          persist-credentials: false
      - uses: loft-sh/github-actions/.github/actions/govulncheck@govulncheck/v1
        with:
          scan-paths: "./... ./cmd/..."
          private-repo: "true"
          gh-access-token: ${{ secrets.GH_ACCESS_TOKEN }}
          slack-webhook-url: ${{ secrets.SLACK_WEBHOOK_URL_CI_TESTS_ALERTS }}
```

Repo with a second Go module in a subdirectory: run one job per module, each with its own `working-directory`. Go comes from that module's go.mod unless `go-version-file` says otherwise.

```yaml
      - uses: loft-sh/github-actions/.github/actions/govulncheck@govulncheck/v1
        with:
          working-directory: staging/example
```

## Notes

The caller checks out its own source and controls `runs-on`, `timeout-minutes`, and fork-guarding at the job level. For large monorepos that need more memory/CPU, override `runs-on` with a larger runner label. Composite action steps cannot declare `timeout-minutes`, so set it on the caller job (10m is reasonable for most modules). A job that hits its timeout is cancelled and sends no Slack alert, so leave headroom.

With `private-repo: true` the action writes a git credential helper for `https://github.com` to the runner's global git config, answering with `gh-access-token`. Later steps in the same job can fetch private loft-sh repos with it too. It replaces an `insteadOf` rewrite to `https://<token>@github.com/`, which broke on ubuntu-24.04 runner image 20261018.339: its curl strips credentials from the effective URL and git then drops the token (DEVOPS-1702).

## Testing

```bash
make test-govulncheck
```

Runs the bats suites in `test/`: `run.bats` against `run.sh` with a stubbed `govulncheck` binary, and `configure-git.bats` against `configure-git.sh` with a throwaway global git config.
