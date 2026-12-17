# ci-backport-labels

Adds a `backport-to-*` label for every supported release line to a CI pull
request into the default branch. When it merges, the existing
[backport workflow](../../../docs/workflows/backport.md) opens the backport pull
requests, so a CI fix on `main` also reaches the release branches instead of
waiting for someone to label it by hand (DEVOPS-2150; the release-4.12 break in
DEVOPS-2148 is the case it prevents).

## What it does

| Stage | Reads | Mutation | Skip and remedy |
|---|---|---|---|
| Read | The pull request from GitHub, live, so a re-run sees current labels | None | Not open, not into the default branch, carries `skip-label`, or opened by a bot: notice, no label |
| Classify | Title against `title-regex`; changed files (renames included) against `ci-paths` | None | Neither matches: notice, no label. File listing fails: warning, label by hand or re-run |
| Lines | `lifecycle-url`: a line is supported while today is before its `eolDate`; security-only lines (on or after `eosDate`) count unless `include-security-only` is `false` | None | Document unreachable or any entry unreadable: warning, no label, label by hand |
| Branch | `repos/{repo}/branches/{branch}` per line not already labelled | None | Branch not cut yet: notice, line skipped. Check fails: warning, label by hand |
| Label | | Adds the missing labels in one call; never removes one | Write refused: warning naming `pull-requests: write`. Nothing missing: no-op |

The job never fails the pull request: every expected miss logs a notice or a
warning with its remedy and exits 0. Labels added with the workflow's
`GITHUB_TOKEN` do not start other workflows, so nothing backports before the
merge; on merge the backport workflow re-reads the labels from GitHub.

The lifecycle document is the same source
[`backport-legacy-allowlist`](../backport-legacy-allowlist) and the CVE
remediation agent already read, so the line list follows the published support
policy without a hardcoded branch list.

## Usage

Run it on `pull_request` so no privileged trigger is needed: the action
checks out no code and only calls the GitHub API. A fork pull request gets a
read-only token, so the label write is refused with a warning and the pull
request stays green.

```yaml
name: CI backport labels

on:
  pull_request:
    branches: [main]
    types: [opened, reopened, synchronize, edited, ready_for_review]

permissions: {}

jobs:
  label:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    continue-on-error: true
    permissions:
      contents: read
      pull-requests: write
    steps:
      - uses: loft-sh/github-actions/.github/actions/ci-backport-labels@ci-backport-labels/v1 # zizmor: ignore[unpinned-uses] -- internal rolling tag
        with:
          pr-number: ${{ github.event.pull_request.number }}
          lifecycle-url: https://www.vcluster.com/docs/api/lifecycle/platform.json
          label-pattern: backport-to-release-{line}
```

For `vcluster-pro` use
`lifecycle-url: https://www.vcluster.com/docs/api/lifecycle/vcluster.json` and
`label-pattern: backport-to-v{line}`.

The default `title-regex` matches `ci:`, `ci(<scope>):` and `fix(ci<...>):`, with an
optional `!`; the inputs table below escapes its `|`.

Remove a label you do not want and add `no-ci-backport`; without it the next
push adds the label back.

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|         INPUT         |  TYPE  | REQUIRED |                   DEFAULT                   |                                                                                                                                                             DESCRIPTION                                                                                                                                                              |
|-----------------------|--------|----------|---------------------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
|    branch-pattern     | string |  false   |                                             |                                                                        Release branch with a {line} placeholder. <br>A line whose branch does not <br>exist yet is skipped. Empty derives <br>it from label-pattern by dropping the <br>backport-to- prefix.                                                                         |
|       ci-paths        | string |  false   |     `".github/"`<br>`"e2e/setup/"`<br>      |                                                                                                       Newline-separated path prefixes; a pull request <br>that changes a file under one <br>of them is a CI pull <br>request.                                                                                                        |
|     github-token      | string |  false   |           `"${{ github.token }}"`           |                                                                                        Token that reads the pull request <br>and its files, checks release branches <br>and adds labels: needs pull-requests: write <br>and contents: read.                                                                                          |
|  include-bot-authors  | string |  false   |                  `"false"`                  |                                                                                                  "true" also labels pull requests opened <br>by bots. Off by default because <br>dependency bots touch .github/ on every <br>bump.                                                                                                   |
| include-security-only | string |  false   |                  `"true"`                   |                                                                         "true" labels security-only lines too (on or after eosDate, before eolDate), <br>because their security releases need working <br>CI. "false" labels only lines before <br>eosDate.                                                                          |
|     label-pattern     | string |   true   |                                             |                                                                                      Backport label with a {line} placeholder <br>for the X.Y line: backport-to-release-{line} for <br>loft-enterprise, backport-to-v{line} for vcluster-pro.                                                                                        |
|     lifecycle-url     | string |   true   |                                             | Lifecycle JSON listing the product's release <br>lines, shape {versions:[{version,eosDate,eolDate}]}: https://www.vcluster.com/docs/api/lifecycle/platform.json for loft-enterprise, <br>https://www.vcluster.com/docs/api/lifecycle/vcluster.json for vcluster-pro. A line is <br>supported while today is before its <br>eolDate.  |
|       pr-number       | string |   true   |                                             |                                                                                                                           Number of the pull request to <br>label, e.g. github.event.pull_request.number.                                                                                                                            |
|      skip-label       | string |  false   |             `"no-ci-backport"`              |                                                                                                                       A pull request carrying this label <br>is left alone, so a person <br>can opt one out.                                                                                                                         |
|      title-regex      | string |  false   | `^(ci(\([^)]*\))?!?:"\|"fix\(ci[^)]*\)!?:)` |                                                                                                                 Extended regex, matched case-insensitively against the <br>title, that marks a CI pull <br>request.                                                                                                                  |

<!-- AUTO-DOC-INPUT:END -->

## Outputs

<!-- AUTO-DOC-OUTPUT:START - Do not remove or modify this section -->

|    OUTPUT    |  TYPE  |                                                                                                 DESCRIPTION                                                                                                  |
|--------------|--------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
|    is-ci     | string |                                                           "true" when the pull request was <br>classified as a CI pull request, <br>else "false".                                                            |
| labels-added | string |                                                            JSON array of the labels this <br>run added. Empty on a no-op <br>re-run or any skip.                                                             |
|    lines     | string | JSON array of the supported release <br>lines read from the lifecycle document, <br>newest first, e.g. ["5.0","4.12"]. Empty when <br>the pull request is not CI <br>or the document could not be <br>read.  |

<!-- AUTO-DOC-OUTPUT:END -->

## Tests

`bats` with a `gh` stub on `PATH` and a local `file://` lifecycle
fixture with a pinned `TODAY`, so the suite needs no network or token:

```bash
bats .github/actions/ci-backport-labels/test
```
