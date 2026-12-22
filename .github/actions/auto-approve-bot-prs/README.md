# Auto-approve bot PRs

Approves PRs from trusted bot authors whose title or branch matches a known
safe pattern, after all other CI checks pass. No API, parse, permission or
input-validation failure in the pull request polling path exits non-zero: each
degrades to an annotated skip and exit 0. The completion path reports unexpected
errors as a failed job.

Refusing to approve is annotated at **error** level, because it is a real
outcome that something downstream may be blocking on (a release cut waiting for
the bump PR to merge, for example). That raises an annotation only; the step
still exits 0, so the job conclusion and any required check stay green.

Safe patterns: `chore(` / `chore:` titles, `fix(deps):` titles,
`backport/` / `renovate/` / `update-platform-version-` branches.

## Completion-driven backport approval

Call the reusable workflow from a `workflow_run: completed` caller. The event
selects a backport-only mode that evaluates required checks once and never
merges. Existing `pull_request` callers keep their polling behavior.

```yaml
on:
  schedule:
    - cron: '17,47 * * * *'
  workflow_run:
    workflows: ['E2E', 'UI CI', 'golangci-lint', 'Unit tests']
    types: [completed]
jobs:
  approve:
    if: >-
      github.event_name == 'schedule' || (github.event_name == 'workflow_run' &&
      github.event.workflow_run.event == 'pull_request' &&
      github.event.workflow_run.head_repository.full_name == github.repository &&
      startsWith(github.event.workflow_run.head_branch, 'backport/'))
    concurrency:
      group: backport-approval-${{ github.event.workflow_run.head_branch || 'schedule' }}
      cancel-in-progress: false
    permissions:
      contents: read
      pull-requests: write
      checks: read
      statuses: read
    uses: loft-sh/github-actions/.github/workflows/auto-approve-bot-prs.yaml@auto-approve-bot-prs/v1
    with:
      trusted-authors: loft-bot
      auto-merge: false
    secrets:
      gh-access-token: ${{ secrets.BOT_APPROVER_PAT }}
```

The workflow names above are the current `loft-enterprise` required-check
producers. Other callers must list their own producers. Keep that list in sync
when a required check moves to another workflow. Do not include this approval
workflow itself. `check_suite` and `check_run` events do not wake workflows for
GitHub Actions checks; use the producing workflows' completion events instead.
See [GitHub's trigger rules](https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#workflow_run).

The handler resolves the completed SHA through the commit-to-PR API, including
reruns with an empty event PR list. It reads current PR eligibility and the union
of classic branch protection and active repository/organization rulesets. Each
required context must be present and green from its configured app. Missing,
pending, failed, cancelled or unreadable requirements skip approval. Optional
checks do not gate this mode. If the test-merge commit has published checks,
those must satisfy the gate too. A base branch with no required checks is
refused, unless the caller sets `extra-required-checks` (below).

Set `extra-required-checks` when a check that is not required on the base branch
must still pass before approval, for example a path-filtered E2E job that cannot
be a required check (vcluster-pro, DEVOPS-2286):

```yaml
    with:
      trusted-authors: loft-bot
      auto-merge: false
      extra-required-checks: 'E2E Tests'
```

Each named check must be a GitHub Actions job of a `pull_request` workflow run
on the PR head whose most informative attempt concluded `success`. A missing,
pending, skipped, cancelled or failed run leaves the PR unapproved, so a head the
check never ran on (a path-filtered workflow that did not trigger, or a release
line whose job has another name) is left for a person. `skipped` does not count
here, unlike for required checks, because a job skipped after a failed dependency
never ran its tests. A commit status or another app's check run with the same
name does not satisfy it. Extra checks gate the head only, not the test-merge
commit. List the workflow that produces each extra check among the
`workflow_run` triggers, so its completion wakes the handler.

On a base branch with no required checks (vcluster-pro v0.35 and v0.36), setting
`extra-required-checks` also switches the gate to every signal on the commit, as
the `pull_request` poll did: each check run, ranked per name and app, must end
`success`, `neutral` or `skipped`, and each commit status `success`, on top of
the extra checks. GitHub Actions runs of the extra checks themselves are left to
the extra-check rule, so a failed `/test-e2e` dispatch does not block. A check
that finishes after every listed workflow is picked up by the schedule. Without
`extra-required-checks`, such a branch is still refused.

Runs from other events do not count, in either direction. A `workflow_dispatch`
of the same workflow on the same head publishes a check with the same name: in
vcluster-pro a `/test-e2e` command does that, runs only the filtered suite, and
its job succeeds even when tests fail, because the command reports through its
own check. Such a run neither satisfies the gate nor hides a failed
`pull_request` run. The handler reads each candidate's job and workflow run from
the job URL in the check run's `details_url`. The publisher sets that URL, and a
custom check posted with `GITHUB_TOKEN` carries the same Actions app id, so a
candidate counts only when the job's `check_run_url` names that check run and the
job belongs to the linked run on the head. The caller job must therefore grant
`actions: read` when it sets `extra-required-checks`:

```yaml
    permissions:
      actions: read     # extra-required-checks: tell pull_request runs apart
      contents: read
      pull-requests: write
      checks: read
      statuses: read
```

Extra checks must also have tested the PR's current base, and no run on a
retargeted PR can show that. A retarget keeps the head SHA, and neither a run's
creation time nor its head SHA ties it to this PR and base: the same commit can
belong to several PRs. So when extra checks are set, the handler reads the PR's
issue events and leaves the PR for a person if its base ever changed
(`base_ref_changed`, or `automatic_base_change_succeeded` when GitHub retargets
after the old base was deleted). That holds whatever E2E ran afterwards: a
`pull_request` run after a reopen, or the `workflow_dispatch` suite
vcluster-pro's `e2e-retarget.yaml` starts for the new base, which never counts
anyway. The issue events API needs `pull-requests: read` or `issues: read`; the
caller's `pull-requests: write` covers it.

The completion job declares no permissions of its own and runs with the caller
job's grant. Callers that do not set `extra-required-checks` need no change.

Only open, ready, same-repository PRs from the trusted authors with a `backport/`
branch qualify. Skip labels still leave the PR for a person. The head, base,
eligibility and checks are read again before posting a review tied to the tested
head. Duplicate completions and reruns do not add a second current approval by
the same approver. The caller's lock serializes completions per branch and gives
the schedule its own queue. Do not share one group across branches: GitHub keeps
one pending run per group, so a later completion would replace a queued run for
another branch. A scheduled run racing a completion can add a second approval of
the same commit, which is harmless.

This privileged handler checks out only the trusted shared action from `main`.
It consumes no PR code or artifacts. CI reads use the caller's `GITHUB_TOKEN`
(or existing `ci-read-token`); review reads/writes use the existing approval
credential. No new secret or organization setting is needed. Branch rules need
only metadata read access. The REST branch endpoint returns classic check app
bindings with `contents: read`. API or schema errors log a warning and fail the job;
policy skips log the PR number and reason. The schedule lists open PRs and runs
the same gate, so a missed event or transient error is retried on a later run.
Candidate errors do not stop the remaining PRs, but fail the job after the sweep.
GitHub schedules can be delayed
or disabled, so timely recovery depends on the schedule remaining active.

Ship the shared change and verify `auto-approve-bot-prs/v1` has advanced before
merging a caller that adds completion events. The completion listener must exist on
the caller's default branch. Backports targeting release branches then use that
listener without having to backport the listener itself.

## Signals treated as CI

Approval is blocked unless every non-self signal on the PR head resolves to
`success`, `skipped`, or `neutral`. The action polls both APIs GitHub uses
to surface CI:

- **Check-runs** (`/commits/:sha/check-runs`) — GitHub Actions and most
  GitHub Apps.
- **Commit statuses** (`/commits/:sha/status`) — legacy CI integrations
  such as Netlify, CircleCI, Travis. A `failure`/`error` state here blocks
  approval even when all check-runs are green.

Because external systems (Netlify in particular) can take a couple of
minutes to register their first `pending` signal, the action enforces a
`wait-min-attempts` floor before it is allowed to emit `ci_green=true`.
This prevents early approval against a PR that looks quiet simply because
slow external checks have not shown up yet.

### Which attempt counts

GitHub keeps every attempt for a name on the same SHA — reruns, and each
concurrency-superseded run — so the poll picks one per name. It ranks by
**information content first, then recency**:

| rank | conclusion | meaning |
|------|------------|---------|
| 3 | not completed | verdict not in yet, wait |
| 2 | success, neutral, failure, timed_out, … | carries a verdict |
| 1 | skipped, cancelled | carries no verdict about the code |

Recency alone is not safe. A workflow that skips its expensive job on a no-op
PR-description edit publishes a `skipped` check-run named after the job that
already **failed** on that SHA, with a later `started_at` — so latest-wins would
pick `skipped`, count it green, and approve a PR whose suite failed. Ranking
keeps the failure. A genuine re-run that *succeeds* still clears it, because
success carries a verdict and recency then decides.

This is not a Checks API artifact and `filter=latest` does not help: that
dedupes within a check suite, and every run gets its own suite, so the API
faithfully returns all attempts.

### Cancelled checks

`cancelled` is neither a pass nor a failure. It is usually GitHub's
concurrency-group cancellation superseding a run, in which case a replacement
is on its way and the cancelled attempt should be ignored once the replacement
registers. So it is held rather than bailed on, and released two ways:

- **Superseded** — a non-completed check-run exists in a **newer check suite**
  than the cancelled one. A rerun is demonstrably in flight, so the wait
  continues until it registers (bounded by `wait-max-attempts`). Suite ids are
  monotonic, which is what makes "newer" observable without `actions: read`.
- **Final** — no newer suite is running. Past `wait-min-attempts` the
  cancellation is treated as real (a human pressed cancel) and approval is
  skipped.

Do not tie this to `wait-min-attempts` alone. A cancelled job queued behind a
long build in the same workflow cannot be replaced until that build finishes,
which is routinely minutes after the floor expires — the bail then discards a
rerun that was still coming. That stalled the `v0.34.7` cut
(vcluster-pro#2155): floor expired 12:49:45, replacement registered 12:51:41.

### Failed checks

A `failure` (or `timed_out`, `action_required`, …) normally means the verdict is
in and approval is skipped. The one exception is the same signal the cancelled
case uses: if a non-completed check-run exists in a **newer check suite** than
the failed one, a rerun is in flight and the failure is held rather than bailed
on, bounded by `wait-max-attempts`.

This matters because nothing re-arms this action. It triggers on `pull_request`
`opened`/`synchronize`, and re-running a check is neither, so the first red poll
used to be the last word even when the rerun went green minutes later. On
vcluster-pro#2367 one flaky spec out of 190 failed at 22:47, the bot gave up at
22:47:42, the rerun passed at 00:54 — and the release cut waiting on that merge
had already timed out.

With nothing newer running, a broken PR still bails on the first poll. That
guarantee is conditional, though: the watermark is not scoped to the failing
check's own name, so an unrelated workflow in a higher-numbered suite holds the
bail until `wait-max-attempts`. Name-scoping would be more precise but would
break the cancelled case it borrows from — a replacement queued behind an earlier
job has not published a check-run to match on yet. The hold stays fail-closed
either way, so the cost is latency and a less specific timeout message, never a
wrong merge.

Commit statuses are excluded from the hold and bail immediately. They carry no
suite id, so a running check suite would otherwise vouch for an external failure
it knows nothing about, and external systems have no rerun concept here.

Refusing to approve is reported as an `::error::`. The job keeps its
`continue-on-error` safety net, so it cannot turn a caller's CI red, but a
refusal is a real outcome and something downstream is often blocking on the merge
that will now never happen. Reported as a notice, it read as a clean green job.

## Keeping a PR for a person

`skip-labels` lists labels that stop approval: a PR carrying any of them is
left for a person, with a notice. The labels are read in the post-CI check,
right before approving, so a label added before a push is always seen by the
run for that push. Runs for older heads already stop at the head check. If
`skip-labels` is set and the labels cannot be read, the PR is not approved.

The backport workflow's AI pass labels its PRs `backport-ai-resolved`, so a
caller that wants AI-written backports reviewed passes
`skip-labels: backport-ai-resolved`.

`backport-needs-review` is always on the list, whatever `skip-labels` says.
[`backport-carry-deletions`](../backport-carry-deletions/README.md) puts it on
a backport whose conflicted cherry-pick it changed or flagged: it deleted files
the source change deletes, or the pick brought back a file the release branch
had deleted.

A backport head that a person pushed is also left for a person, unless the push
left the diff unchanged (a rebase): GitHub then moves this approver's approval to
the new head, and the gate keeps its bot pass there (ENGQA-1983). In a repo that
runs the QA review gate (`qa-review-gate`), the gate gives its bot pass
(`qa-review` from GitHub Actions with the external id `qa-review-gate:bot`) only
to a head the bot itself made, or to a rebase that kept this approver's approval. When the newest `qa-review` run on the head is
anything else (an out-of-scope pass, a panel verdict, an override), neither
approval path approves, so a person who pushes a conflict fix cannot merge it on
the bot's approval alone. On the pull request event path, a missing gate also
prevents approval and logs a warning to add the gate. If the run cannot be
read, the PR is not approved.

## Merging

With `auto-merge: true` the action tries a **plain merge first**, and uses
GitHub's auto-merge queue (`--auto`) only as a fallback. Set
`allow-auto-merge-fallback: false` to disable queueing. A refused direct merge
then emits an error annotation; resolve the block and rerun on the current head.
This keeps the merge tied to the checked SHA even when branch rules do not
require status checks.

The action carries the pull request head SHA from the triggering event through
the run. It checks that SHA once before polling CI and again after CI passes. If
Renovate or another actor updates the branch while an older run is still
polling, that run skips approval.

Mergeability is decided last. The preflight before the CI wait rejects only
what is already definitive: a moved head, a merge conflict GitHub has reported,
and an approving token that matches the PR author or cannot read the PR (HTTP
401, 403 or 404 stops at once with the status). Metadata GitHub has not computed
yet (`mergeable: null`) does not block there. After every other check has
finished, the post-CI check polls up to 10 times, 3 s apart, for a definitive
value: a conflict or a moved head discards the run, and a value still `null`
after that budget does not, because the merge API enforces conflicts and
stranding a run whose CI already passed on slow metadata is worse. Transient
read failures are retried at both points.

Both merge calls pass `--match-head-commit`. For a direct merge, GitHub checks
the SHA atomically when it merges, so that path can only land the commit this
run tested. For the `--auto` fallback, GitHub CLI forwards the SHA as
`expectedHeadOid` when it enables auto-merge, which guards enqueueing only.
GitHub can leave auto-merge enabled after a later push by an actor with write
permission; any eventual merge then relies on the repository's required checks
and stale-approval settings for the new head, not on this run's original SHA.

The approval step checks the current head again and submits the review with
`commit_id` set to the event head SHA that passed CI. A push between that check
and the API call cannot attach this run's approval to the new commit. The step
reports success only when GitHub returns an approved review for the tested SHA.
The merge step runs only after that approval has been confirmed.
Repositories that require approvals to be invalidated after a later push must
still enforce that through their branch protection or ruleset settings.

The merge step uses `merge-token` when supplied, otherwise it keeps the existing
behavior and uses `github-token`. This lets a caller approve with an identity
that differs from the PR author, then merge with an identity that has a path
through branch protection. The merge identity may match the PR author because
GitHub forbids self-review, not self-merge.

By the time the merge step runs, every other check is already green and the PR
is approved, so there is normally nothing left for the queue to wait on.
`--auto` additionally requires the repository's `allow_auto_merge` setting,
which is invisible from here and silently turns the merge into a no-op when it
is off — and a merge that never happens strands whatever is waiting on it (the
`vcluster-release` orchestrator blocks on exactly this merge during a legacy
release cut).

`--auto` still has a job: a required check that registered *after* the CI wait
declared green legitimately refuses a merge right now but can complete later.
Queueing is the right answer there, so a refused plain merge degrades to it.

A successful queue is **not** a promise that the PR lands. Other refusals reach
the same fallback and need a human, not patience: a strict "must be up to date
with base" rule with no auto-update queues indefinitely; a conflict introduced by
a base commit landing during the CI wait (up to ~15 min at the default
90 × 10 s) needs the rebase `check-pr-ready.sh` asks for; and `allow_auto_merge`
being off makes the queue request itself the silent no-op this ordering exists to
avoid. So the queued warning names what to check rather than asserting the merge
will complete on its own.

Each merge call is retried **once** after a short sleep. By this point the run
has already made up to 90 CI polls, up to 20 pull request reads and the approval
call, so secondary rate limiting is a live risk, and the two merge attempts would
otherwise fire back-to-back — one blip could take out both and escalate a
transient failure as though it were a policy refusal.

A PR that is approved but ends up merged by neither path is annotated at
**error** level, carrying both underlying `gh` errors, since this is the only
place that cause is knowable. Those two reasons are the diagnosis; the
branch-protection checklist that follows them applies only if they point at
policy rather than a transient API error. Re-runs stay quiet: an already-merged
PR is benign, and a PR closed unmerged is a human decision.

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|           INPUT           |  TYPE  | REQUIRED |                                  DEFAULT                                   |                                                                                              DESCRIPTION                                                                                              |
|---------------------------|--------|----------|----------------------------------------------------------------------------|-------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| allow-auto-merge-fallback | string |  false   |                                  `"true"`                                  |                                                                     Allow queued auto-merge if the direct <br>merge is refused.                                                                       |
|        auto-merge         | string |  false   |                                 `"false"`                                  |                                                         Merge the PR after approving it, <br>directly where possible. See README "Merging".                                                           |
|       ci-read-token       | string |  false   |                                                                            | Token for the read-only CI poll <br>only; defaults to the caller GITHUB_TOKEN, <br>which needs `checks: read` and `statuses: read`. Never <br>the approving PAT. See README "Tokens <br>by purpose".  |
|       github-token        | string |   true   |                                                                            |                                   PAT used to read PR state <br>and approve. Must NOT match the <br>PR author. Also used to merge <br>when merge-token is omitted.                                    |
|       merge-method        | string |  false   |                                 `"squash"`                                 |                                                                                  Merge method (squash|merge|rebase)                                                                                   |
|        merge-token        | string |  false   |                                                                            |             Optional token used only to merge <br>when auto-merge is true. Defaults to <br>github-token. It may match the PR <br>author, but needs a merge path <br>on the base branch.               |
|        skip-labels        | string |  false   |                                                                            |      Comma-separated labels that keep a PR <br>for a person: a PR carrying <br>one is never approved. Read after <br>CI, right before approving. backport-needs-review is <br>always included.        |
|      trusted-authors      | string |  false   | `"renovate[bot],ops-dependency-updater[bot],loft-bot,github-actions[bot]"` |                                                                              Comma-separated list of trusted bot logins                                                                               |
|     wait-max-attempts     | string |  false   |                                   `"90"`                                   |                                                                         Max polling attempts waiting for other <br>CI checks                                                                          |
|     wait-min-attempts     | string |  false   |                                   `"12"`                                   |                          Minimum polls before ci_green=true is allowed. <br>Prevents early approval while slow external <br>checks (e.g. Netlify) have not yet registered.                            |
|    wait-sleep-seconds     | string |  false   |                                   `"10"`                                   |                                                                                   Seconds between polling attempts                                                                                    |

<!-- AUTO-DOC-INPUT:END -->

## Tokens by purpose

Approving needs a PAT, because GitHub forbids self-approval and the approver
identity must differ from the PR author. Reading CI state does not. Merging may
need another identity when branch protection restricts pushes. The steps are
split:

| Step | Token |
|------|-------|
| `check-pr-ready`, `check-pr-after-ci`, *Approve PR* | `github-token` (PAT) |
| *Wait for other CI to pass*, `check-qa-bot-pass` | `ci-read-token`, defaulting to `GITHUB_TOKEN` |
| *Merge PR* | `merge-token`, defaulting to `github-token` |

Do not point `ci-read-token` at the approving PAT.
**Fine-grained PATs cannot call the Checks API at all** — there is no `Checks`
permission to grant, and the fine-grained permissions reference lists no
`/check-runs` endpoints. The poll would fail on every attempt and the action
would default-deny forever. This is not hypothetical: it stalled the `v0.36.1`
release cut for ~70 minutes (DEVOPS-1254).

Note that a fine-grained PAT appears to work on a **public** repository, where
`/check-runs` answers with no credentials at all, so working there proved nothing
about a private caller. Do not extrapolate the reverse: `GITHUB_TOKEN` is scoped
by the `permissions:` block whatever the repository's visibility, so the grants
below are required either way.

## Required caller permissions

Unless the caller supplies `ci-read-token`, it must grant these itself. They
cannot be added by this action or by the reusable workflow that wraps it: per GitHub, *"the `GITHUB_TOKEN` permissions
passed from the caller workflow can be only downgraded (not elevated) by the
called workflow"*, and any permission the caller omits defaults to `none`.

```yaml
permissions:
  contents: read
  pull-requests: write
  checks: read      # CI poll: /commits/:sha/check-runs
  statuses: read    # CI poll: /commits/:sha/status
```

Omitting `checks`/`statuses` does not fail loudly. CI stays green, the job stays
green, and the PR is simply never approved.

## Usage

The `permissions:` block is part of the usage, not an optional extra. Copying
this snippet without it reproduces the silent no-approve failure described above.

```yaml
jobs:
  auto-approve:
    runs-on: ubuntu-latest
    permissions:
      contents: read
      pull-requests: write
      checks: read      # CI poll: /commits/:sha/check-runs
      statuses: read    # CI poll: /commits/:sha/status
    steps:
      - uses: loft-sh/github-actions/.github/actions/auto-approve-bot-prs@auto-approve-bot-prs/v1
        with:
          github-token: ${{ secrets.GH_ACCESS_TOKEN }}
```

If the caller genuinely cannot grant `checks: read` (an org policy pinning the
default token, say), pass `ci-read-token` instead: a classic PAT with `repo`
scope, or a GitHub App token. Both can reach the Checks API. A fine-grained PAT
cannot, so `github-token` is never a valid value for it.

## Log safety

Everything this action reports is externally controlled: `gh`'s output is
GitHub's, check-run names and commit-status contexts belong to whoever posted
them, the authenticated login comes from the API, and `merge-method` comes from
the calling workflow. A bare CR in any of those is enough to forge an
annotation, because CR terminates a log line for the runner and a line starting
`::` is parsed as a workflow command.

So every such value goes through `safe`/`sanitize_for_log` from
`src/lib/log.sh` before it reaches a log line — one rule for the whole action,
rather than a per-field argument about which API fields are trustworthy. If
that lib is missing the scripts fail loudly instead of falling back to
unsanitized output, since a silent fallback would reopen every channel at once.

## Testing

```bash
make test-auto-approve-bot-prs
```

Runs the bats suites in `test/` against the shell scripts in `src/`.
Assertions that must be able to fail live in `test/assertions.bash`: a bare
`! grep` is inert under the `set -e` that bats runs test bodies with, so negative
assertions use `assert_no_match`. This applies to negated *helper functions* too,
not just inline `grep`.
