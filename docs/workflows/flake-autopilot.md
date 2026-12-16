# Flake autopilot

Four reusable workflows that run the QA flake fixer for a repository's nightly e2e run: `flake-autopilot.yaml` reads the failed nightly, reruns the failed specs, hands each group to the fixer agent and reports in the nightly's Slack thread; `flake-autopilot-verify.yaml` verifies a draft PR the agent opened and lets the agent revise it; `flake-autopilot-merged.yaml` moves the ticket when a fix PR merges; `flake-autopilot-refresh.yaml` keeps the agent's GitHub credential fresh. The scripts live in the [`flake-autopilot` action](../../.github/actions/flake-autopilot/README.md), which every job uses at the `flake-autopilot/v1` tag: the scripts arrive with the action, and the tag is the one callers pin. A merge that changes any of the four workflows advances that same tag, as a change to the action does.

The caller keeps the triggers and the repository's settings. It is a thin workflow per reusable one, with the file names below: the autopilot starts the verification by file name, and the workload identity federation rules pin the caller's workflow paths.

Three of the four callers sign in to the agents' workspace, and each has its own federation rule, pinned to that caller's file on `main` (`.yaml`, exact name): the nightly, the verification and the credential refresh each pass their own `anthropic-federation-rule-id`. The rules come from `scripts/cma-wif-inventory.json` in loft-sh/ai-agents and are created on every merge there. The caller jobs must not use a GitHub Environment: it changes the token's subject and the rule stops matching.

A hand run is a dispatch of the caller with `run-id`, `issue-id` or `ref`; it runs the deployed agents with the credentials the workflow holds, so nobody needs a key of that workspace.

## Usage

`.github/workflows/flake-autopilot.yaml` in the calling repository:

```yaml
on:
  workflow_run:
    workflows: ["E2E Ginkgo nightly tests"]
    types: [completed]
  workflow_dispatch:
    inputs:
      run-id: { description: "Failed nightly run id", required: false, type: string }
      ref: { description: "Release branch or tag to triage", required: false, type: string }
      issue-id: { description: "Linear ticket to check", required: false, type: string }
      requester: { description: "Linear user id who asked", required: false, type: string }
      skip-reruns: { description: "Skip the reruns", required: false, type: boolean, default: false }

permissions:
  contents: read

jobs:
  autopilot:
    uses: loft-sh/github-actions/.github/workflows/flake-autopilot.yaml@flake-autopilot/v1
    permissions:
      id-token: write
      contents: read
      actions: write
      pull-requests: write
    with:
      run-id: ${{ inputs.run-id }}
      ref: ${{ inputs.ref }}
      issue-id: ${{ inputs.issue-id }}
      requester: ${{ inputs.requester }}
      skip-reruns: ${{ inputs.skip-reruns || false }}
      nightly-workflow: E2E Ginkgo nightly tests
      nightly-workflow-file: e2e-ginkgo-nightly.yaml
      report-artifact: ginkgo-report
      e2e-workflow: e2e-ginkgo.yaml
      e2e-optional-inputs: ginkgo-repeat,use-license-server,arch,compose-with-pr,run-label
      lint: hack/flake-lint.sh
      release-branches: ${{ vars.FLAKE_AUTOPILOT_RELEASE_BRANCHES }}
      slack-channel: ${{ vars.FLAKE_AUTOPILOT_SLACK_CHANNEL }}
      slack-qa-group: ${{ vars.FLAKE_AUTOPILOT_SLACK_QA_GROUP }}
      slack-team-groups: ${{ vars.FLAKE_AUTOPILOT_SLACK_TEAM_GROUPS }}
      anthropic-federation-rule-id: fdrl_0123456789abcdef
      anthropic-service-account-id: svac_0123456789abcdef
      anthropic-organization-id: 00000000-0000-0000-0000-000000000000
      anthropic-workspace-id: wrkspc_0123456789abcdef
      vault-id: ${{ vars.FLAKE_AUTOPILOT_VAULT_ID }}
      github-app-id: ${{ vars.FLAKE_AUTOPILOT_GITHUB_APP_ID }}
      github-app-installation-id: ${{ vars.FLAKE_AUTOPILOT_GITHUB_APP_INSTALLATION_ID }}
    secrets:
      qa-gh-app-private-key: ${{ secrets.QA_GH_APP_PRIVATE_KEY }}
      qa-bot-client-id: ${{ secrets.QA_BOT_CLIENT_ID }}
      qa-bot-client-secret: ${{ secrets.QA_BOT_CLIENT_SECRET }}
      linear-token: ${{ secrets.LINEAR_TOKEN }}
      slack-bot-token: ${{ secrets.SLACK_BOT_TOKEN_CI_TESTS_ALERTS }}
```

`.github/workflows/flake-autopilot-verify.yaml` takes `pr-number`, `ginkgo-label` and `round` from its `workflow_dispatch` and passes the same settings, `reviewers`, the two Slack inputs, the identities and the secrets. `flake-autopilot-merged.yaml` runs on the caller's `pull_request: closed` and passes `pr-number`, `base-ref` and the two Linear secrets. `flake-autopilot-refresh.yaml` runs on the caller's schedule and passes `github-app-repository`, the identities and the App key.

## Inputs

The settings default to loft-enterprise's values, the repository the autopilot was built on. The workspace sign-in, the vault and the GitHub App are the caller's own.

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|            INPUT             |  TYPE   | REQUIRED |                               DEFAULT                               |                                                                                                          DESCRIPTION                                                                                                          |
|------------------------------|---------|----------|---------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| anthropic-federation-rule-id | string  |   true   |                                                                     |                                                                  Workload identity federation rule that signs <br>the repository into the agents' workspace                                                                   |
|  anthropic-organization-id   | string  |   true   |                                                                     |                                                                                            Anthropic organization of the workspace                                                                                            |
| anthropic-service-account-id | string  |   true   |                                                                     |                                                                                                 Service account of that rule                                                                                                  |
|    anthropic-workspace-id    | string  |   true   |                                                                     |                                                                                             Workspace the agents are deployed in                                                                                              |
|     e2e-optional-inputs      | string  |  false   | `"ginkgo-repeat,use-license-server,arch,compose-with-pr,run-label"` |                                      Dispatch inputs that e2e workflow takes <br>beyond ginkgo-label, ginkgo-focus, head-sha and concurrency-key; <br>run-label is required for a rerun                                       |
|         e2e-workflow         | string  |  false   |                         `"e2e-ginkgo.yaml"`                         |                                                                          File name of the e2e workflow <br>the reruns and the verification dispatch                                                                           |
|        github-app-id         | string  |   true   |                                                                     |                                                                                               GitHub App the agent writes with                                                                                                |
|  github-app-installation-id  | string  |   true   |                                                                     |                                                                                       Installation of that App on this <br>repository                                                                                         |
|    ignored-label-prefixes    | string  |  false   |                                                                     |                                                                      Comma-separated label prefixes (such as `cluster:`) that never <br>decide a group                                                                        |
|        ignored-labels        | string  |  false   |                                                                     |                                                                    Comma-separated labels that never decide a <br>group, on top of the built-in <br>ones                                                                      |
|           issue-id           | string  |  false   |                                                                     |                                                                   Linear ticket of a flaky test <br>to check instead of a run, <br>for example ENGQA-1392                                                                     |
|             lint             | string  |  false   |                       `"hack/flake-lint.sh"`                        |                                                                                     Path of the flake lint script <br>in the repository                                                                                       |
|       nightly-workflow       | string  |  false   |                    `"E2E Ginkgo nightly tests"`                     |                                                                             Name of the nightly e2e workflow <br>whose failed runs are processed                                                                              |
|    nightly-workflow-file     | string  |  false   |                     `"e2e-ginkgo-nightly.yaml"`                     |                                                                                                  File name of that workflow                                                                                                   |
|           path-map           | string  |  false   |                                                                     |             Comma-separated from=to prefix pairs that turn <br>a path the report prints into <br>the path the tree has, for <br>example vendor/github.com/loft-sh/vcluster/=staging/github.com/loft-sh/vcluster/              |
|             ref              | string  |  false   |                                                                     |                                                Release branch or tag whose newest <br>nightly run to triage, for example <br>v5.0.0-rc.7: no fix PR, no ticket, <br>no reruns                                                 |
|    release-branch-format     | string  |  false   |                           `"release-X.Y"`                           |                                                  How the repository names a release <br>branch, with X and Y for <br>the version: release-X.Y, or vX.Y in <br>vcluster-pro                                                    |
|       release-branches       | string  |  false   |                                                                     |                                                                             Comma-separated release branches whose nightlies can <br>be triaged                                                                               |
|       report-artifact        | string  |  false   |                          `"ginkgo-report"`                          | Name of the Ginkgo report artifact <br>the nightly uploads. A `platform-image` file <br>next to `report.json` in it, when <br>the nightly records one, is the <br>Platform image the reruns and the <br>verification install  |
|          requester           | string  |  false   |                                                                     |                                                             Linear user id of the person <br>who asked on the ticket; the <br>answer on the ticket mentions them                                                              |
|      rerun-skip-labels       | string  |  false   |                                                                     |                     Comma-separated labels of specs only the <br>nightly can run, such as `nodetype:real-nodes`: <br>their groups get no rerun through <br>the e2e workflow, and the report <br>says why                      |
|            run-id            | string  |  false   |                                                                     |         Id of a failed nightly run <br>to process (the number in its URL): on main, or <br>on a release branch or one <br>of its tags for a triage <br>without a fix. Empty when the <br>caller runs after a nightly          |
|         skip-reruns          | boolean |  false   |                               `false`                               |                                                                         Skip the fresh-cluster reruns of the <br>failed specs (replays of old runs)                                                                           |
|        slack-channel         | string  |  false   |                                                                     |                                                                   Slack channel the nightly's alert lands <br>in; the report is a reply <br>in that thread                                                                    |
|        slack-qa-group        | string  |  false   |                                                                     |                                                                                             Slack user group of the QA <br>team                                                                                               |
|      slack-team-groups       | string  |  false   |                                                                     |                                                                                   JSON object from Linear team key <br>to Slack user group                                                                                    |
|          test-roots          | string  |  false   |                              `"e2e/"`                               |                                     Comma-separated directories a flake fix may <br>change, each a prefix of a <br>file path, for example e2e/,staging/github.com/loft-sh/vcluster/e2e/                                       |
|           vault-id           | string  |   true   |                                                                     |                                                                                 Vault that holds this repository's GitHub <br>MCP credential                                                                                  |

<!-- AUTO-DOC-INPUT:END -->

## Secrets

`qa-gh-app-private-key` is required. Without the Linear secrets the ticket steps run dry; without the Slack token nothing is posted.

<!-- AUTO-DOC-SECRETS:START - Do not remove or modify this section -->

|        SECRET         | REQUIRED |                                    DESCRIPTION                                     |
|-----------------------|----------|------------------------------------------------------------------------------------|
|     linear-token      |  false   |                    Linear API token for the ticket <br>lookups                     |
|   qa-bot-client-id    |  false   | Linear OAuth client id of the <br>QA bot; without it the Linear <br>steps run dry  |
| qa-bot-client-secret  |  false   |                   Linear OAuth client secret of the <br>QA bot                     |
| qa-gh-app-private-key |   true   |                           Private key of the GitHub App                            |
|    slack-bot-token    |  false   |                Slack bot token for the nightly's <br>alert channel                 |

<!-- AUTO-DOC-SECRETS:END -->

## What stays in the caller

The caller's e2e workflow takes `run-label` and names its runs by it, so the autopilot finds the reruns it dispatched. The caller holds the flake lint script and its PR check. The verify caller is named `flake-autopilot-verify.yaml`, the file name the autopilot dispatches.

## Tests

`make test-flake-autopilot` runs the bats tests of the report fetch and the Python tests of the scripts. `test-flake-autopilot.yaml` runs them on every pull request that touches the action or the workflows.
