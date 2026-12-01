# Refresh flake fixer GitHub credential

Reusable workflow that mints the flake fixer's GitHub App credential into the repository's vault on a schedule, so the agent's sessions always find a fresh one. One vault per repository. See [flake-autopilot](flake-autopilot.md) for the caller's shape.

## Usage

```yaml
on:
  schedule:
    - cron: '7,47 */2 * * *'
    - cron: '27 1-23/2 * * *'
  workflow_dispatch:

permissions: {}

jobs:
  refresh:
    uses: loft-sh/github-actions/.github/workflows/flake-autopilot-refresh.yaml@flake-autopilot/v1
    permissions:
      id-token: write
      contents: read
    with:
      github-app-repository: ${{ github.repository }}
      # the identities as in flake-autopilot.yaml
    secrets:
      qa-gh-app-private-key: ${{ secrets.QA_GH_APP_PRIVATE_KEY }}
```

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|            INPUT             |  TYPE  | REQUIRED | DEFAULT |                                         DESCRIPTION                                         |
|------------------------------|--------|----------|---------|---------------------------------------------------------------------------------------------|
| anthropic-federation-rule-id | string |   true   |         | Workload identity federation rule that signs <br>the repository into the agents' workspace  |
|  anthropic-organization-id   | string |   true   |         |                           Anthropic organization of the workspace                           |
| anthropic-service-account-id | string |   true   |         |                                Service account of that rule                                 |
|    anthropic-workspace-id    | string |   true   |         |                            Workspace the agents are deployed in                             |
|        github-app-id         | string |   true   |         |                              GitHub App the agent writes with                               |
|  github-app-installation-id  | string |   true   |         |                      Installation of that App on this <br>repository                        |
|    github-app-repository     | string |   true   |         |                  Repository the credential is minted for, <br>owner/name                    |
|           vault-id           | string |   true   |         |                Vault that holds this repository's GitHub <br>MCP credential                 |

<!-- AUTO-DOC-INPUT:END -->

## Secrets

<!-- AUTO-DOC-SECRETS:START - Do not remove or modify this section -->

|        SECRET         | REQUIRED |          DESCRIPTION          |
|-----------------------|----------|-------------------------------|
| qa-gh-app-private-key |   true   | Private key of the GitHub App |

<!-- AUTO-DOC-SECRETS:END -->
