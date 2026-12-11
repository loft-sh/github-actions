# Security wording

Finds wording that can name a security flaw in text that is about to become
public, so that a person can look before it leaves a private repository: a
pull request title and body, the commit messages in a range, or a release body
in a file.

The action reports; it does not decide. A match sets `result=match` and the
step succeeds, so a later job bound to a protected Environment can wait for an
approver. The approver asks for neutral wording ("describe what the code does
now, not the flaw it fixes"), or approves when the text is already public. The
[security-wording reusable workflow](../../../docs/workflows/security-wording.md)
wires this up for pull requests.

## What it matches

[`rules.toml`](rules.toml) holds the one list every caller uses:

- **Terms** such as `vulnerab`, `exploit`, CVE and GHSA ids, `security`,
  `bypass`, `escalat`, `injection`, `leak`, `unauthenticated`,
  `privilege`, `unauthori[sz]`, `XSS`, `SSRF` and `RCE`, matched
  case-insensitively, one line at a time.
- **Allow entries** for wording that is not about a flaw: `securityContext`,
  Pod Security Standards, security groups, least privilege, privileged pods,
  goroutine and connection leaks, fault injection, freeze bypass teams, our own
  vulnerability scanners, and so on. An allow entry clears a term only where its
  own match covers the whole term match, so "a security fix next to the
  securityContext field" is still held.
- **Dependency changes.** On a subject such as `fix(deps): ...` or
  `[release-5.0] chore(deps): ...`, and in the rest of that commit message,
  advisory references (CVE and GHSA ids, `security`, `vulnerab`) are
  cleared: a dependency bump names the public advisory it picks up, which the
  git conventions allow. Other terms are still held. A pull request with a
  dependency title has its body skipped, since Renovate copies upstream
  release notes into it.

Every entry carries examples, and the test suite checks each one, so an entry
cannot drift from what it claims. To add a false positive seen in practice, add
an allow entry with a reason and an example in your own neutral words. This
repository is public: never paste the held text itself.

A keyword list is deterministic and cheap, and it misses a flaw described in
neutral words. It is one layer, next to the authoring conventions and keeping
embargoed issues in a private Linear team.

## Trust model

The lists are read from this action, never from the checkout, so a pull request
cannot weaken the rules it is judged against. `skip-branches` is matched
against the branch name, so it is ignored for a fork, whose branch names the
author chooses.

Two parts of a pull request are judged on the author's own say-so, so treat
them as aids rather than a boundary. A title in dependency form, such as
`fix(deps): ...`, clears advisory references in the title and skips the body.
Text between `<!-- CURSOR_SUMMARY -->` markers, and in HTML comments, is not
scanned. Each commit is still judged by its own subject, and the publish-time
scans see whatever actually ships.

The log and the job summary repeat the held lines, so readers of the calling
repository's Actions runs can read them. On a private repository that is the
same audience as the pull request. On a public repository the text is public
already.

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|      INPUT      |  TYPE  | REQUIRED |  DEFAULT  |                                                                                                                             DESCRIPTION                                                                                                                             |
|-----------------|--------|----------|-----------|---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
|      body       | string |  false   |           |                                                                Pull request body. Pass the github.event.pull_request.body <br>context. HTML comments and bot review <br>summaries are not scanned.                                                                  |
|     branch      | string |  false   |           |                                                                                   Branch matched against skip-branches. Pass the <br>github.event.pull_request.head.ref context.                                                                                    |
|  commit-scope   | string |  false   | `"full"`  |                full scans each commit message, subject <br>scans only its first line. Use <br>full where whole messages become public <br>(the OSS mirror replays them), and subject where only subjects <br>do (a changelog built from subjects).                  |
|  fail-on-match  | string |  false   | `"false"` |                                                                                          true fails the step when anything <br>matches. The default reports and succeeds.                                                                                           |
|      from       | string |  false   |           |                                           Range start for commit messages, exclusive. <br>Pass the github.event.pull_request.base.sha context. Needs a <br>checkout with fetch-depth 0. Empty skips <br>commit messages.                                            |
| head-repository | string |  false   |           |                                       Repository the branch lives on. Pass <br>the github.event.pull_request.head.repo.full_name context. A fork chooses <br>its own branch names, so skip-branches <br>is ignored for one.                                         |
|  skip-branches  | string |  false   |           |                  Comma-separated glob patterns. When branch matches <br>one, nothing is scanned. Intended for <br>branches that carry text which is <br>already public, such as the OSS <br>sync branches. Always pass head-repository alongside.                   |
|    text-file    | string |  false   |           |                        Path to a text file to <br>scan, such as a release body <br>before it is published. Each line <br>is judged on its own, so <br>a changelog entry for a dependency <br>change may name the advisory it <br>picks up.                          |
|      title      | string |  false   |           | Pull request title. Pass the github.event.pull_request.title <br>context. A dependency title, such as <br>one starting with chore(deps):, clears advisory <br>references (CVE and GHSA ids, the word security) in the title, and <br>the body is then not scanned.  |
|       to        | string |  false   | `"HEAD"`  |                                                                                                              Range end for commit messages, inclusive.                                                                                                              |

<!-- AUTO-DOC-INPUT:END -->

## Outputs

<!-- AUTO-DOC-OUTPUT:START - Do not remove or modify this section -->

|   OUTPUT    |  TYPE  |                                       DESCRIPTION                                        |
|-------------|--------|------------------------------------------------------------------------------------------|
| match-count | string |                     Number of findings, one per term <br>and line.                       |
|   result    | string | pass, match, skipped (skip-branches matched), or error <br>when the scan could not run.  |
|   skipped   | string |              true when skip-branches matched and nothing <br>was scanned.                |

<!-- AUTO-DOC-OUTPUT:END -->

## Usage

### Pull requests

Call the reusable workflow and require its `Verdict` job:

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
      commit-scope: full
      skip-branches: 'automation/sync-from-oss-*'
```

Before the check is required, create the Environment (default name
`security-wording-review`) in the calling repository:

- required reviewers: the team cleared to see undisclosed advisories;
- **Prevent self-review** on, so an author cannot clear their own text;
- deployment branches: all branches, since a pull request run deploys from its
  merge ref.

Each approval is recorded in the Environment's deployment history, which is
also where to count waits when tuning the allow list.

Pick `commit-scope` by what becomes public. `full` where whole commit
messages are replayed into a public repository, as `oss-commit-sync` does;
`subject` where only subjects reach a changelog. An edit to the pull request,
including one by a bot, starts a new run, and a run that matches waits for its
own approval.

### Before publishing

Scan a range before a mirror pushes it, or a release body before it is
published, and stop or wait on a match:

```yaml
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          fetch-depth: 0
          persist-credentials: false

      - id: wording
        uses: loft-sh/github-actions/.github/actions/security-wording@security-wording/v1
        with:
          # The last commit the mirror already published.
          from: ${{ env.LAST_EXPORTED_SHA }}
          to: HEAD
          text-file: release-notes.md
```

Then run the publishing job only after a job bound to the same Environment,
conditioned on `steps.wording.outputs.result == 'match'`, or set
`fail-on-match: true` to stop outright. Treat `error` as a failure: a scan
that could not run judged nothing.

## Permissions

`contents: read`. The action makes no API calls and needs no token. It needs
`python3` 3.11 or newer and `git`, which GitHub-hosted Ubuntu runners have.

## Testing

```bash
make test-security-wording
```
