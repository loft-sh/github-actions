# Flake autopilot verify

Reusable workflow that verifies a draft PR the flake fixer opened: the flake lint on its diff, the whole feature three times at the PR head, then the PR's own checks. When everything passes it marks the PR ready and asks Eng-QA for the review; when a run or a check fails, the fixer revises its fix on the same branch and the caller runs this workflow again, at most three rounds. See [flake-autopilot](flake-autopilot.md) for the caller's shape.

## Usage

`.github/workflows/flake-autopilot-verify.yaml` in the calling repository, with that file name: the autopilot dispatches it by name.

```yaml
on:
  workflow_dispatch:
    inputs:
      pr-number: { description: "Draft PR on a flake-fixer/ branch", required: true, type: string }
      ginkgo-label: { description: "Label filter of the feature", required: true, type: string }
      round: { description: "1, then +1 per revision", required: false, type: number, default: 1 }

permissions:
  contents: read

jobs:
  verify:
    uses: loft-sh/github-actions/.github/workflows/flake-autopilot-verify.yaml@flake-autopilot/v1
    permissions:
      id-token: write
      contents: read
      actions: write
      checks: read
      pull-requests: write
    with:
      pr-number: ${{ inputs.pr-number }}
      ginkgo-label: ${{ inputs.ginkgo-label }}
      round: ${{ inputs.round }}
      reviewers: ${{ vars.FLAKE_AUTOPILOT_REVIEWERS }}
      # the settings, Slack inputs, identities and secrets as in flake-autopilot.yaml
```

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|            INPUT             |  TYPE  | REQUIRED |                               DEFAULT                               |                                                                                                          DESCRIPTION                                                                                                          |
|------------------------------|--------|----------|---------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| anthropic-federation-rule-id | string |   true   |                                                                     |                                                                  Workload identity federation rule that signs <br>the repository into the agents' workspace                                                                   |
|  anthropic-organization-id   | string |   true   |                                                                     |                                                                                            Anthropic organization of the workspace                                                                                            |
| anthropic-service-account-id | string |   true   |                                                                     |                                                                                                 Service account of that rule                                                                                                  |
|    anthropic-workspace-id    | string |   true   |                                                                     |                                                                                             Workspace the agents are deployed in                                                                                              |
|     e2e-optional-inputs      | string |  false   | `"ginkgo-repeat,use-license-server,arch,compose-with-pr,run-label"` |                                      Dispatch inputs that e2e workflow takes <br>beyond ginkgo-label, ginkgo-focus, head-sha and concurrency-key; <br>run-label is required for a rerun                                       |
|         e2e-workflow         | string |  false   |                         `"e2e-ginkgo.yaml"`                         |                                                                          File name of the e2e workflow <br>the reruns and the verification dispatch                                                                           |
|         ginkgo-label         | string |   true   |                                                                     |                                                                     Ginkgo label filter of the feature <br>the fix belongs to; every spec <br>of it runs                                                                      |
|        github-app-id         | string |   true   |                                                                     |                                                                                               GitHub App the agent writes with                                                                                                |
|  github-app-installation-id  | string |   true   |                                                                     |                                                                                       Installation of that App on this <br>repository                                                                                         |
|    ignored-label-prefixes    | string |  false   |                                                                     |                                                                      Comma-separated label prefixes (such as `cluster:`) that never <br>decide a group                                                                        |
|        ignored-labels        | string |  false   |                                                                     |                                                                    Comma-separated labels that never decide a <br>group, on top of the built-in <br>ones                                                                      |
|             lint             | string |  false   |                       `"hack/flake-lint.sh"`                        |                                                                                     Path of the flake lint script <br>in the repository                                                                                       |
|       nightly-workflow       | string |  false   |                    `"E2E Ginkgo nightly tests"`                     |                                                                             Name of the nightly e2e workflow <br>whose failed runs are processed                                                                              |
|    nightly-workflow-file     | string |  false   |                     `"e2e-ginkgo-nightly.yaml"`                     |                                                                                                  File name of that workflow                                                                                                   |
|           path-map           | string |  false   |                                                                     |             Comma-separated from=to prefix pairs that turn <br>a path the report prints into <br>the path the tree has, for <br>example vendor/github.com/loft-sh/vcluster/=staging/github.com/loft-sh/vcluster/              |
|          pr-number           | string |   true   |                                                                     |                                                                                               Draft PR on a flake-fixer/ branch                                                                                               |
|    release-branch-format     | string |  false   |                           `"release-X.Y"`                           |                                                  How the repository names a release <br>branch, with X and Y for <br>the version: release-X.Y, or vX.Y in <br>vcluster-pro                                                    |
|       report-artifact        | string |  false   |                          `"ginkgo-report"`                          | Name of the Ginkgo report artifact <br>the nightly uploads. A `platform-image` file <br>next to `report.json` in it, when <br>the nightly records one, is the <br>Platform image the reruns and the <br>verification install  |
|      rerun-skip-labels       | string |  false   |                                                                     |                     Comma-separated labels of specs only the <br>nightly can run, such as `nodetype:real-nodes`: <br>their groups get no rerun through <br>the e2e workflow, and the report <br>says why                      |
|          reviewers           | string |  false   |                                                                     |                                                                      Comma-separated GitHub logins asked for the <br>review when the team request fails                                                                       |
|            round             | number |  false   |                                 `1`                                 |                                                                                   1 on the first verification, +1 <br>after each revision                                                                                     |
|        slack-channel         | string |  false   |                                                                     |                                                                                        Slack channel the nightly's alert lands <br>in                                                                                         |
|        slack-qa-group        | string |  false   |                                                                     |                                                                                             Slack user group of the QA <br>team                                                                                               |
|          test-roots          | string |  false   |                              `"e2e/"`                               |                                     Comma-separated directories a flake fix may <br>change, each a prefix of a <br>file path, for example e2e/,staging/github.com/loft-sh/vcluster/e2e/                                       |
|           vault-id           | string |   true   |                                                                     |                                                                                 Vault that holds this repository's GitHub <br>MCP credential                                                                                  |

<!-- AUTO-DOC-INPUT:END -->

## Secrets

<!-- AUTO-DOC-SECRETS:START - Do not remove or modify this section -->

|        SECRET         | REQUIRED |                                    DESCRIPTION                                     |
|-----------------------|----------|------------------------------------------------------------------------------------|
|     linear-token      |  false   |                    Linear API token for the ticket <br>lookups                     |
|   qa-bot-client-id    |  false   | Linear OAuth client id of the <br>QA bot; without it the Linear <br>steps run dry  |
| qa-bot-client-secret  |  false   |                   Linear OAuth client secret of the <br>QA bot                     |
| qa-gh-app-private-key |   true   |                           Private key of the GitHub App                            |
|    slack-bot-token    |  false   |                Slack bot token for the nightly's <br>alert channel                 |

<!-- AUTO-DOC-SECRETS:END -->
