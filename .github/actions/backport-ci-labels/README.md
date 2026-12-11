# Backport labels for CI pull requests

Adds one `backport-to-*` label per active release line to a CI pull request into
the default branch. When the pull request merges, the repository's existing
backport workflow reads those labels and opens the release-branch pull requests.
Without this, a CI fix merged to `main` reaches no release branch unless someone
labels it by hand (DEVOPS-2150, the release-4.12 break in DEVOPS-2148).

## What counts as a CI pull request

A pull request that is open, targets the default branch, and either:

- has a title starting with `ci(`, `ci:`, `ci!` or `fix(ci)`, case-insensitive, or
- changes a file under one of the `paths` prefixes, by default `.github/` and
  `e2e/setup/`. A rename counts on its old path too.

Pull requests by an `ignore-authors` login (Renovate and Dependabot by default)
are skipped, because those bots open their own release-branch pull requests. A
pull request carrying `opt-out-label` (default `skip-auto-backport`) is skipped,
so removing an unwanted backport label and adding the opt-out keeps it removed.

## Which lines get a label

The active lines come from the docs lifecycle JSON, the source the CI failure
feed (architecture ADR 004) and the loft-enterprise Renovate base-branch sync
already use: `platform.json` for loft-enterprise, `vcluster.json` for
vcluster-pro. A version counts when it is `active` and its `eosDate` has not
passed; the dates win over a status the docs site has not rebuilt yet.
Security-only (`eos`) lines are labelled only with `include-eos: "true"`,
matching linear-webhook-service, which adds them only when their release is
attached. End-of-life lines are never labelled.

Each line maps to a label through `label-pattern`, and to a branch by dropping the
`backport-to-` prefix. A line whose branch is not cut yet is skipped and picked up
on the next update after the cut.

## Failure behaviour

The step never fails the pull request on an expected miss. An unreadable pull
request, file list, lifecycle source or label write logs a warning with a
remedy, adds no label, and exits 0. A failed branch check keeps the label,
because a missed backport costs more than a label someone removes. Only an
invalid input exits 1, so a broken caller shows on the pull request adding it.

Re-runs are no-ops: the step adds only labels the pull request lacks and never
removes one.

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|     INPUT      |  TYPE  | REQUIRED |              DEFAULT              |                                                                                                                                       DESCRIPTION                                                                                                                                        |
|----------------|--------|----------|-----------------------------------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
|    dry-run     | string |  false   |             `"false"`             |                                                                                                 "true" to read everything and log <br>the labels it would add without <br>adding them.                                                                                                   |
|  github-token  | string |  false   |      `"${{ github.token }}"`      |                                                                                                        Token with pull-requests: write and contents: <br>read on the repository.                                                                                                         |
| ignore-authors | string |  false   | `"renovate[bot],dependabot[bot]"` |                                                                   Comma or newline separated logins whose <br>pull requests are skipped. Renovate and <br>Dependabot open their own release-branch pull <br>requests.                                                                    |
|  include-eos   | string |  false   |             `"false"`             |                                                                         "true" to also label security-only (eos) <br>lines. Off by default: those lines <br>take only the fixes their release <br>owners pick.                                                                           |
| label-pattern  | string |   true   |                                   | Backport label for one release line, <br>with {version} for <major>.<minor>. The branch <br>is the label without its backport-to- <br>prefix. loft-enterprise uses backport-to-release-{version}, vcluster-pro backport-to-v{version}, <br>the same patterns as linear-webhook-service.  |
| lifecycle-url  | string |   true   |                                   |                                  Docs lifecycle JSON for the repository's <br>product: https://www.vcluster.com/docs/api/lifecycle/platform.json for loft-enterprise, https://www.vcluster.com/docs/api/lifecycle/vcluster.json for <br>vcluster-pro.                                    |
| opt-out-label  | string |  false   |      `"skip-auto-backport"`       |                                                                                                 Label that turns the job off <br>for one pull request. Empty disables <br>the opt-out.                                                                                                   |
|     paths      | string |  false   |      `".github/,e2e/setup/"`      |                                                                    Comma or newline separated path prefixes. <br>A pull request changing a file <br>under one of them is a <br>CI pull request, whatever its title.                                                                      |
|   pr-number    | string |   true   |                                   |                                                                                                     Number of the pull request to <br>label, e.g. github.event.pull_request.number.                                                                                                      |
|   repository   | string |  false   |   `"${{ github.repository }}"`    |                                                                                                                 Repository of the pull request, in <br>owner/repo form.                                                                                                                  |

<!-- AUTO-DOC-INPUT:END -->

## Outputs

<!-- AUTO-DOC-OUTPUT:START - Do not remove or modify this section -->

| OUTPUT |  TYPE  |                                                                       DESCRIPTION                                                                        |
|--------|--------|----------------------------------------------------------------------------------------------------------------------------------------------------------|
| added  | string |                                JSON array of the labels this <br>run added. Empty on a re-run, <br>a dry run, or a skip.                                 |
| ci-pr  | string |                                   "true" when the pull request is <br>a CI pull request into the <br>default branch.                                     |
| labels | string | JSON array of the backport labels <br>the pull request should carry. Empty <br>when it is not a CI <br>pull request or the lines could <br>not be read.  |

<!-- AUTO-DOC-OUTPUT:END -->

## Usage

Next to the repository's `.github/workflows/backport.yaml`. The job reads the
pull request through the API and never checks out its code, so it is safe on
`pull_request_target`.

```yaml
name: Backport labels for CI pull requests

on:
  pull_request_target: # zizmor: ignore[dangerous-triggers] -- labels only; no PR code is checked out or run
    types: [opened, reopened, synchronize, edited]
    branches: [main]

permissions: {}

jobs:
  label:
    runs-on: ubuntu-latest
    timeout-minutes: 5
    permissions:
      contents: read
      pull-requests: write
    steps:
      - uses: loft-sh/github-actions/.github/actions/backport-ci-labels@backport-ci-labels/v1 # zizmor: ignore[unpinned-uses] -- internal rolling tag
        with:
          pr-number: ${{ github.event.pull_request.number }}
          label-pattern: backport-to-release-{version}
          lifecycle-url: https://www.vcluster.com/docs/api/lifecycle/platform.json
```

Labels added with `GITHUB_TOKEN` start no other workflow, so they do not fire a
`labeled` run. The backport workflow's merge path re-reads the pull request's
labels from GitHub when it merges, which is where these labels take effect.

## Tests

```bash
bats .github/actions/backport-ci-labels/test/*.bats
```
