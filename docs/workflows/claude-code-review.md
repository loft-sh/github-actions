# Claude Code Review

Runs Claude-powered code review on same-repository pull requests. Both the caller
and this reusable workflow must check that the head repository equals the base
repository before passing the API key. Fork PRs skip review. The job grants only
`contents: read` and `pull-requests: write`; it does not build or run PR scripts.

Callers should use `pull_request`. During the transition, legacy
`pull_request_target` callers are also accepted for same-repository PRs. A
separate inventory tracks caller migration.

Claude posts inline findings when it has feedback. The workflow disables
progress comments so Claude Code authenticates to Git before any private ref
fetch. It fetches Git history so Claude can use a three-dot diff of the event's
base and head commits, including when the base branch has advanced.

## Usage

```yaml
on:
  pull_request:
    types: [opened, synchronize, reopened]

permissions: {}

jobs:
  claude-review:
    if: github.event.pull_request.head.repo.full_name == github.repository
    permissions:
      contents: read
      pull-requests: write
    uses: loft-sh/github-actions/.github/workflows/claude-code-review.yaml@claude-code-review/v1
    with:
      model: claude-opus-5-5
    secrets:
      anthropic-api-key: ${{ secrets.ANTHROPIC_API_KEY }}
```

Set `model` to pin the review model. Without it Claude Code picks the action's
default, which changes when the pinned `claude-code-action` digest moves.

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

| INPUT |  TYPE  | REQUIRED | DEFAULT |                                                                  DESCRIPTION                                                                  |
|-------|--------|----------|---------|-----------------------------------------------------------------------------------------------------------------------------------------------|
| model | string |  false   |         | Claude model for the review, passed <br>to Claude Code as --model (for example claude-opus-5-5). <br>Empty keeps the action's default model.  |

<!-- AUTO-DOC-INPUT:END -->

## Secrets

<!-- AUTO-DOC-SECRETS:START - Do not remove or modify this section -->

|      SECRET       | REQUIRED |                  DESCRIPTION                  |
|-------------------|----------|-----------------------------------------------|
| anthropic-api-key |   true   | Anthropic API key for Claude Code <br>Review  |

<!-- AUTO-DOC-SECRETS:END -->
