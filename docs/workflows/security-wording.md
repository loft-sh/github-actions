# Security wording

Holds a pull request whose title, body or commit messages match the shared term list of the [security-wording](../../.github/actions/security-wording/README.md) action until an approver of a protected Environment approves it. Make the `Verdict` job a required check.

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|     INPUT     |  TYPE  | REQUIRED |           DEFAULT           |                                                                      DESCRIPTION                                                                       |
|---------------|--------|----------|-----------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------|
| commit-scope  | string |  false   |          `"full"`           | full scans whole commit messages, subject <br>only their first lines. Use full <br>where whole messages become public, as <br>through the OSS mirror.  |
|  environment  | string |  false   | `"security-wording-review"` |                        Environment whose required reviewers approve a <br>match. It must exist in the <br>calling repository.                          |
| skip-branches | string |  false   |                             |              Comma-separated glob patterns of same-repository head <br>branches that carry already public text <br>and are not scanned.                |

<!-- AUTO-DOC-INPUT:END -->

## Outputs

<!-- AUTO-DOC-OUTPUT:START - Do not remove or modify this section -->

| OUTPUT |                VALUE                |                   DESCRIPTION                    |
|--------|-------------------------------------|--------------------------------------------------|
| result | `"${{ jobs.scan.outputs.result }}"` | Scan result: pass, match, skipped or <br>error.  |

<!-- AUTO-DOC-OUTPUT:END -->

## Usage

```yaml
name: Security wording

on:
  pull_request:
    types: [opened, edited, synchronize, reopened]

permissions: {}

jobs:
  security-wording:
    permissions:
      contents: read
    uses: loft-sh/github-actions/.github/workflows/security-wording.yaml@security-wording/v1
    with:
      skip-branches: 'automation/sync-from-oss-*'
```

Require the check `security-wording / Verdict` on the protected branches. See the action README for the Environment setup and the trust model.
