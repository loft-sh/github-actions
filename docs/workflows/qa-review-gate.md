# QA review gate

Reusable workflow that turns the review panel's QA verdict into the `qa-review`
check-run, opens `qa-test-run` next to it (green when the PR adds no e2e spec,
waiting otherwise), handles the `/qa-review override [<reason>]` (tech leads, staff engineers, QA) and
`/qa-review human` comments, passes trusted bot PRs (backports, flake fixer) on the
head the bot opened, and after the e2e workflow finishes completes `qa-test-run`
(red when a spec the PR adds did not run or pass). A `/test-e2e` run is a `workflow_dispatch` on the
PR's head branch, so the gate finds the PR through the run's head commit. Wraps the
composite action of the same name, adding a sparse checkout of this repo at the
revision the caller's tag resolved to and the mode selection from the event name. The
caller filters the events in its job `if:` so most reviews and comments spin no runner.

Once the panel hands a PR off at its review limit (`Review run: limit`, loft-sh/ai-agents#664),
`qa-review` on that PR says "panel review limit reached, a code owner decides" instead of asking
for `/vcluster-review`, on the handoff's head and on every later push: the panel refuses every new
review there, so a person decides and an override clears the check.

Caller (vcluster-pro, loft-enterprise):

```yaml
name: QA review gate

on:
  pull_request:
    types: [opened]
  pull_request_review:
    types: [submitted]
  issue_comment:  # zizmor: ignore[dangerous-triggers]
    types: [created]
  workflow_run:  # zizmor: ignore[dangerous-triggers]
    workflows: ['vCluster Pro E2E CI (e2e)', 'vCluster OSS E2E CI (Ginkgo)']  # loft-enterprise: its one e2e workflow
    types: [completed]

permissions: {}

jobs:
  gate:
    if: >-
      (github.event_name == 'pull_request' && ((github.event.pull_request.user.login == 'loft-bot' && startsWith(github.event.pull_request.head.ref, 'backport/')) || (github.event.pull_request.user.login == 'vcluster-qa-bot[bot]' && startsWith(github.event.pull_request.head.ref, 'flake-fixer/')))) ||
      (github.event_name == 'pull_request_review' && github.event.review.user.login == 'loft-bot') ||
      (github.event_name == 'issue_comment' && github.event.issue.pull_request && startsWith(github.event.comment.body, '/qa-review')) ||
      (github.event_name == 'workflow_run' && contains(fromJSON('["pull_request", "workflow_dispatch"]'), github.event.workflow_run.event))
    permissions:
      checks: write
      statuses: write
      pull-requests: write
      contents: read
      actions: read
    uses: loft-sh/github-actions/.github/workflows/qa-review-gate.yaml@qa-review-gate/v2 # zizmor: ignore[unpinned-uses] -- internal loft-sh workflow, pinned by its own rolling tag by policy
    with:
      report-trees: 'ginkgo-report=,oss-ginkgo-report=staging/github.com/loft-sh/vcluster/'  # vcluster-pro only
    secrets:
      org-token: ${{ secrets.GH_ACCESS_TOKEN }}
      slack-webhook-url: ${{ github.event_name == 'issue_comment' && secrets.SLACK_WEBHOOK_URL_DEV_PR_REVIEWS || '' }}
```

Before a ruleset requires `qa-test-run` on a branch, that branch's e2e workflow must set
its `run-name` to `E2E for PR #<n> (<label>) at <head-sha> onto <base-ref>`. The gate skips a
native PR run without `onto <base-ref>`, and it needs `at <head-sha>` to find the commit a
`/test-e2e` run on a fork tested. On a branch with the old format a passing e2e run leaves
the required check waiting. In loft-enterprise the format comes with #9611 and its
backports, so `release-4.11` and `release-4.12` qualify only after those merge.

## Backport pass (`backport-pass`)

With `backport-pass: true` (loft-enterprise only), a head that a person pushes to a
`backport/` PR of `bot-prs` gets a green `qa-review`. The source PR was reviewed on main,
so a conflict fix does not wait for the panel or a QA override.

- The run has the external id `qa-review-gate:backport`, not the bot pass. So
  `auto-approve-bot-prs` does not approve the head. A developer approves it.
- `qa-test-run` is graded as before: out of scope, or waiting for an e2e run of the new specs.
- A QA override that carries to the new head stays on both checks, so a later `block` does
  not replace it.
- A re-run of the job on a head that already has a panel verdict, a request for a person or
  an override writes no new green.
- A later panel verdict of `block` on the same head turns `qa-review` red. A `pass`,
  `needs_human` or `not_run` verdict, or a scope regrade, keeps the green.
- Only a `synchronize` event writes it. An `edited` or `reopened` event does not replace a verdict.
- A PR that a person opens on a `backport/` branch gets no change.

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|        INPUT         |  TYPE   | REQUIRED |                                      DEFAULT                                       |                                                                                                                                                                       DESCRIPTION                                                                                                                                                                        |
|----------------------|---------|----------|------------------------------------------------------------------------------------|----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
|    backport-pass     | boolean |  false   |                                      `false`                                       |                                                                     true: a head a person pushed <br>to a backport/ PR of bot-prs <br>passes qa-review (not the bot pass, so auto-approve skips it). qa-test-run is graded <br>as before. A panel block still <br>fails qa-review.                                                                       |
| base-bound-workflows | string  |  false   |                                                                                    |                                     Comma-separated file names of e2e workflows <br>whose suite depends on the PR <br>base (vcluster-pro: e2e.yaml). A dispatch run of <br>one counts only when its run-name <br>ends with `onto <base-ref>`. Empty: a dispatch <br>run that names no base counts <br>for any base.                                      |
|       bot-prs        | string  |  false   |              `"loft-bot:backport/,vcluster-qa-bot[bot]:flake-fixer/"`              |                                                                                                                  Comma-separated login:branch-prefix pairs whose PRs pass <br>both check-runs on every head the <br>bot itself pushed.                                                                                                                   |
|      check-name      | string  |  false   |                                   `"qa-review"`                                    |                                                                                                                                                              Name of the verdict check-run.                                                                                                                                                              |
|    e2e-workflows     | string  |  false   |                                                                                    |                                                                            Comma-separated names of the e2e workflows <br>whose runs count for the test-run <br>check: the same list as the <br>workflow_run trigger. Empty: only the workflow <br>of the run that finished.                                                                             |
|   override-logins    | string  |  false   |                                                                                    |                                                                                                                                Comma-separated logins allowed to run /qa-review <br>override, on top of override-teams.                                                                                                                                  |
|    override-teams    | string  |  false   |       `"loft-sh/eng-tech-leads,loft-sh/eng-staff-engineers,loft-sh/eng-qa"`        |                                                                                                             Comma-separated org/slug teams whose members may <br>run /qa-review override. Membership is read <br>with the org-token secret.                                                                                                              |
|     panel-login      | string  |  false   |                                    `"loft-bot"`                                    |                                                                                                                                                            Login that posts the panel review.                                                                                                                                                            |
|     parked-paths     | string  |  false   |                                                                                    |                                                                     Comma-separated glob patterns (the qa-paths syntax) of e2e <br>suites that no CI runs. New <br>specs in a file under one <br>are not required by the test-run <br>check. Empty: every new spec is <br>required.                                                                      |
|      pr-number       | string  |  false   |                                                                                    |                                                                               Sweep: grade this one PR under <br>its head queue (set by the sweep itself, one run per PR). Empty on <br>the manual run: list the open <br>PRs lacking a check and start <br>a run per PR.                                                                                |
|       qa-paths       | string  |  false   | `"e2e*/**,staging/github.com/loft-sh/vcluster/e2e/**,.github/workflows/e2e*.yaml"` |                                                                                          Comma-separated glob patterns of the QA-owned <br>paths the review panel runs on. <br>A PR that touches none of <br>them passes both check-runs as out <br>of scope.                                                                                            |
|       qa-team        | string  |  false   |                                 `"loft-sh/eng-qa"`                                 |                                                                                                                                            org/slug of the team asked for <br>a review on /qa-review human.                                                                                                                                              |
|     report-trees     | string  |  false   |                                 `"ginkgo-report="`                                 |                                                                        Comma-separated artifact=path-prefix pairs: which Ginkgo report <br>artifact covers which source tree. One <br>tree by default; vcluster-pro adds oss-ginkgo-report=staging/github.com/loft-sh/vcluster/.                                                                         |
| review-exempt-logins | string  |  false   |                                                                                    |                                                                                                                 Comma-separated logins: a head one of <br>them pushed to a PR one <br>of them opened skips the review-paths <br>review.                                                                                                                  |
|     review-paths     | string  |  false   |                                                                                    |                                                        Comma-separated glob patterns (the qa-paths syntax) of paths <br>whose commit needs a finished panel <br>review before merge, on top of <br>the QA-owned paths; any finished review <br>passes there. Empty: only the QA-owned <br>paths.                                                         |
|   test-check-name    | string  |  false   |                                  `"qa-test-run"`                                   |                                                                                                                                    Name of the check-run that says <br>whether the new e2e specs ran <br>and passed.                                                                                                                                     |
|  unselected-labels   | string  |  false   |                                                                                    | Comma-separated artifact=label pairs: a Ginkgo label <br>that neither the PR run nor <br>/test-e2e of that report tree can <br>select. On an automated backport, a <br>new spec with the label that <br>no run attempted does not turn <br>qa-test-run red when the source PR <br>added the same spec. Empty by <br>default: every skipped spec counts.  |

<!-- AUTO-DOC-INPUT:END -->
