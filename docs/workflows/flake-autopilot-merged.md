# Flake autopilot merged

Reusable workflow for the moment a flake fixer PR merges: it moves the Linear ticket the PR names to Ready for Release and says why. See [flake-autopilot](flake-autopilot.md) for the caller's shape.

## Usage

```yaml
on:
  pull_request:
    types: [closed]
    branches: [main]

permissions:
  contents: read

jobs:
  ticket:
    if: github.event.pull_request.merged == true && startsWith(github.event.pull_request.head.ref, 'flake-fixer/')
    uses: loft-sh/github-actions/.github/workflows/flake-autopilot-merged.yaml@flake-autopilot/v1
    permissions:
      contents: read
      pull-requests: read
    with:
      pr-number: ${{ github.event.pull_request.number }}
      base-ref: ${{ github.event.pull_request.base.ref }}
    secrets:
      qa-bot-client-id: ${{ secrets.QA_BOT_CLIENT_ID }}
      qa-bot-client-secret: ${{ secrets.QA_BOT_CLIENT_SECRET }}
```

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|   INPUT   |  TYPE  | REQUIRED | DEFAULT |                                            DESCRIPTION                                            |
|-----------|--------|----------|---------|---------------------------------------------------------------------------------------------------|
| base-ref  | string |   true   |         | Branch the pull request merged into; <br>the ticket move reads the scripts' <br>settings from it  |
| pr-number | string |   true   |         |                                      The merged pull request                                      |

<!-- AUTO-DOC-INPUT:END -->

## Secrets

<!-- AUTO-DOC-SECRETS:START - Do not remove or modify this section -->

|        SECRET        | REQUIRED |                                 DESCRIPTION                                 |
|----------------------|----------|-----------------------------------------------------------------------------|
|   qa-bot-client-id   |  false   | Linear OAuth client id of the <br>QA bot; without it the move <br>runs dry  |
| qa-bot-client-secret |  false   |                Linear OAuth client secret of the <br>QA bot                 |

<!-- AUTO-DOC-SECRETS:END -->
