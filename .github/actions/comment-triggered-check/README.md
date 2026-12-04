# Comment-triggered check

Turns a pull request comment such as `/test-e2e snapshots` into a check-run on the
pull request's head commit, and completes that check-run when the caller's work
finishes.

The action never runs tests. It decides whether a command should run, resolves
the pull request identity that the event does not carry, and owns the check-run
lifecycle. What runs in between is entirely the caller's business, which is why
this lives here and the e2e half lives in the product repo.

## Why the check-run is created through the API

An `issue_comment` run has `GITHUB_SHA` set to the last commit on the default
branch and `GITHUB_REF` set to the default branch. Every check-run GitHub
publishes automatically for such a workflow therefore attaches to the default
branch and is invisible on the pull request. Creating one against the resolved
head SHA is the only way to get a row the reviewer can see, and it is a
consequence of the trigger rather than a stylistic choice.

The same fact is why `head-sha`, `head-ref` and `base-ref` are outputs. Nothing
downstream can infer them: a plain `actions/checkout` in a job of this workflow
takes the default branch, and `github.base_ref` is empty. `head-ref` is the
branch rather than the commit, which a caller needs when it hands the real work
to a separate, non-privileged run: `gh workflow run --ref` takes a branch or a
tag and never a SHA.

## Giving the check its own group

A check-run created with `github-token` joins the oldest `github-actions` check
suite on the commit, so the pull request lists it under an unrelated workflow,
for example "CodeQL / e2e-platform: …". The API cannot choose the suite. A
check-run created by a GitHub App gets that app's own suite and is listed under
its own name.

Pass `app-client-id` and `app-private-key` for an app with `checks: write`, to
both `start` and `finish`. The action mints the token itself and uses it for the
check-run calls only; the pull request and permission reads keep `github-token`.

Only the identity that opened a check-run can complete it, so the action
decides per command:

- `start` reads `finish-workflow` (default `e2e-ginkgo.yaml`) on the ref the
  caller will dispatch: the pull request's branch, or the target branch for a
  fork. It opens the check with the app only when that file passes
  both app inputs to `finish`. Older branches keep `github-token`.
- `finish` reads the check-run's owner and completes it with the matching
  token.

Without the app inputs, or when the token cannot be minted, nothing changes.

## Handing the work to a non-privileged run

This section describes same-repository pull requests (`is-fork: "false"`). A
fork's branch does not exist in the base repository, so fork runs follow the
model in [Forks are opt-in](#forks-are-opt-in): dispatch from the base branch and
check out `head-sha`.

Worth doing, and the reason `head-ref` exists. A workflow triggered by
`issue_comment` is privileged, so if it checks out the pull request and then
calls a local action with `uses: ./...`, the *action definition* comes from the
pull request and executes with repository secrets and a write token. CodeQL
flags that as `actions/untrusted-checkout-toctou`, correctly.

Keeping this action's jobs free of any checkout and dispatching the actual work
to a `workflow_dispatch` run on the head branch avoids it: that run is not a
privileged trigger, and its trust model is the one a normal pull request run
already has.

Pass three things along, not one. The check-run id, so the dispatched workflow
can finish what this one opened, and **both** refs, because they answer
different questions:

| output | what it is for |
| --- | --- |
| `head-ref` | the `--ref` of the dispatch. It selects which copy of the workflow runs, and it must be a branch or tag, never a SHA |
| `head-sha` | the commit the check-run was opened on, and the commit the run must actually test |

They can disagree. `head-sha` is resolved from the API when the comment arrives;
`--ref` names a branch, and `github.sha` in the dispatched run is whatever that
branch pointed at when the run started. A push in between means the run tests a
different commit and publishes its verdict against the one in the check-run,
which reads as a result for code that was never tested.

So the dispatched workflow should take `head-sha` as an input and compare it
against `github.sha` before doing any work, stopping if they differ. Pinning
every checkout to `head-sha` is the thorough version; refusing to run is the
cheap one, and either beats reporting the wrong commit.

## Forks are opt-in

`issue_comment` is a privileged trigger. It runs from the default branch of the
base repository with that repository's secrets and a write token, so a workflow
that checks out and executes pull request code from a fork hands both to whoever
opened the fork. GitHub's guidance is explicit that privileged workflows "must
not explicitly check out untrusted code, including from pull request forks".

Forks remain refused by default. A caller may set `allow-forks: "true"` only
when it deliberately provides a safe execution path for the resolved fork SHA.
In that mode, `start` checks the commenter's repository permission and requires
`write`, `maintain`, or `admin`.

The command tests the pull request head at the moment `start` opens the check,
and `head-sha` pins that commit for the rest of the run. Pushes after that do
not change it. Re-runs of the command workflow are refused for forks
(`rerun-not-allowed`), because a re-run replays the old comment against the
current head. A push in the seconds between the comment and `start` is not
detected.

Keep the privileged preparation job free of checkouts and secrets. Run fork
code in a separate `workflow_dispatch` run loaded from the base branch. In that
run, pin every checkout to `head-sha`, set `persist-credentials: false`, and set
`cache-mode: read` so the fork run cannot write shared caches.

## Who may run it

From `author_association` in the event payload: `OWNER`, `MEMBER` and
`COLLABORATOR` may, anything else may not, and an empty value is a no rather
than a default yes.

Be precise about what that means, because the output is named `should-run` and
could be read as more than it is. An association is not a permission level.
`MEMBER` means organization membership, not access to this repository, and
`COLLABORATOR` says someone was added without saying at what level, so a
read-only collaborator passes. That coarse check remains sufficient for a
same-repository command. When `allow-forks` is enabled, the action performs the
precise permission lookup and refuses anyone below write access.

## The three modes

`start` parses the comment, authorizes the commenter, resolves the pull request,
and opens the check-run. A same-repository request takes two API calls. An
allowed fork takes one additional permission lookup. A comment that is not a
command takes none.

`finish` resolves the terminal outcome and completes it. Give it the check-run
id from `start` and the raw job results; it computes the conclusion so the
matrix lives in a tested script rather than in workflow YAML.

`link` records the run a check-run was dispatched to, for the optional reply
below. It needs only the check-run id and the run URL.

## The outcome matrix fails closed

| Condition | Conclusion |
| --- | --- |
| `report-conclusion` is set and recognised | that value. **The only path to `neutral`** |
| the suite or the build was cancelled | `cancelled` |
| anything else | `failure` |

Two mappings are deliberately absent, and they are the point.

An empty report after the job ran does **not** become `cancelled`. That state
also covers a failed checkout, setup, artifact download or cloud login, and
`cancelled` is not a cheap default: the `auto-approve-bot-prs` action holds a
cancelled check while it waits for a replacement and then refuses approval, so a
mis-mapped `cancelled` stalls auto-approve instead of failing cleanly.

A skipped suite after a successful build does **not** become `neutral`, because
`neutral` is an acceptable verdict and an unexplained skip is not an acceptable
outcome. Report `neutral` only from something that actually inspected the run,
such as a test report saying zero specs matched.

Values outside `success failure neutral cancelled timed_out` are rejected with a
warning and fail closed, so an unexpected value can never read as green.

## Repeated commands are GitHub's job, not this action's

Typing the same command twice should not build twice, but the action does not
deduplicate. Give the caller's suite job a `concurrency` group built from
`concurrency-key`, with `cancel-in-progress: true`. The key already carries the
pull request number, so it stays per-PR even when every run is dispatched from
the same branch.
GitHub then supersedes the older run, and the superseded job still triggers the
caller's `always()` finish job, which closes its check-run as `cancelled`.

This was originally built here instead, and it was a mistake worth recording.
Deduplicating in the action meant listing check-runs, resolving the workflow run
behind each one, and closing the orphans left by lost runners, which needed
three extra API calls, a run id smuggled through `external_id`, a staleness
rule, and a `queue: max` on the calling job to close the check-then-create race
it introduced. Every failure mode in that machinery ended the same way: starting
a duplicate build, the exact thing it existed to prevent. The platform already
does this correctly.

The one thing lost is that a repeat cancels the running suite rather than
replying "already running". That is the same behaviour a new push already gets
on the main pull request gate, so it is at least consistent.

## Optional focus parsing

Set `parse-focus: "true"` when the command accepts a trailing focus expression:

```text
/test-e2e snapshots --focus "creates a snapshot"
```

The label filter must come first and `--focus` must be the final option; the
whole remaining value becomes the focus. One matching pair of outer quotes is
removed only when it encloses the whole expression. An unescaped inner matching
quote leaves the value as typed. Whitespace inside the expression remains
significant. Spaces or tabs may separate the filter, marker and expression. The
action only parses the two values—the caller decides how to combine them. With
`run-ginkgo`, Ginkgo ANDs the label filter and focus, so the focus can only
narrow the selected suite.

## Optional target parsing

Set `target-name` when one command can route the same filter to independently
dispatched targets. This enables target parsing; the accepted targets default
to `pro oss` and can be overridden with `allowed-targets`:

```text
/test-e2e private-nodes --target pro
/test-e2e coredns --target oss --focus "resolves a service"
```

`--target` follows the label filter and must immediately precede an optional
final `--focus`. The value is one token matched exactly against the
whitespace-separated allowlist. A missing value reports `malformed-target`; a
value outside the allowlist reports `invalid-target`.

A caller that invokes this action once per target sets `target-name` on each
invocation. An explicit different target returns `target-not-selected`
before authorization or API calls, so it opens no check-run. An omitted target
selects every invocation and preserves the existing fan-out behavior.
Every value in `allowed-targets` needs a matching invocation.
`target-not-selected` is silent; do not render it as a refusal.

## Optional repeat and runs

Set `parse-repeat: "true"` and `parse-runs: "true"` to accept a count before
the final `--focus`:

```text
/test-e2e snapshots --repeat 5 --focus "creates a snapshot"
/test-e2e snapshots --runs 3
```

- `--repeat N` (1 to `max-repeat`, default 10) is one run. The action only parses it: pass the
  `repeat` output to your runner, for example as Ginkgo's `--repeat=N`. This
  counts extra repeats, so `--repeat 3` runs the suite four times. The
  check is named `... (repeat N)` and gets its own concurrency key, so it does
  not cancel a plain run of the same filter.
- `--runs N` (1 to `max-runs`, default 5) opens N check-runs, `... (run k/N)`, each with its own
  concurrency key. Dispatch one run per entry of the `runs` output. Posting the
  same command again replaces the runs one for one. `--runs 1` is a plain
  command. If any check cannot be opened, the ones already opened are closed and
  nothing runs.

Callers can lower these caps with `max-repeat` and `max-runs`, for example:

```yaml
parse-repeat: "true"
parse-runs: "true"
max-repeat: "3"
max-runs: "2"
```

Both caps must be whole numbers of at least 1. `max-repeat` cannot exceed 10,
and `max-runs` cannot exceed 5. Invalid configuration fails before a check or
comment is changed.

They cannot be combined yet (`repeat-and-runs`): the cost would be runs times
repeat. A missing or non-numeric value reports `malformed-repeat` or
`malformed-runs`, a value outside the range `repeat-out-of-range` or
`runs-out-of-range`.

## Optional reply

Set `reply: "true"` and pass `comment-id` to answer every command with one
reply that links its runs. `start` reacts with :eyes:, posts the reply, and
stamps each check-run it opens with a small JSON `external_id`: the reply id,
the workflow attempt, the row label and, once linked, the run URL. Pass `run-label`
to name the rows, such as `Pro`; `--runs` and `--repeat` add `run k of N` or
`repeat N`.

```text
:rocket: `/test-e2e snapshots` started 2 runs on `abc1234`. This comment updates when they finish.

- Pro: running, [watch the run](...)
- OSS: passed, [view the run](...)
```

After each dispatch, call `link` with the check-run id and the run URL that
`gh workflow run` prints. `link` adds the URL to the check's `external_id`, so it
edits the check: pass it the same app inputs as `start` when the app opened the
check. `finish` then redraws the reply with the outcome.
The reply is edited in place, so it notifies nobody, and each new command gets
its own reply so older runs stay findable. A re-run of the workflow reuses the
reply, and its checks, stamped with the new attempt, replace the rows. The reply
is posted saying the command is starting, never that it failed, because its
first version is the one notification emails carry.

The reply is a view of the check-runs. Its hidden state holds only the command
and the commit; which rows exist, their labels, status and run links all come
from the checks on the commit stamped with this reply, newest attempt only.
Every writer lists those checks on the stored commit, its own commit and the
pull request's current head, redraws the whole reply, reads it back, and writes
again if it differs. Listing the head lets a writer from an older attempt find a
re-run on a newer commit. A job that overwrites the reply with an older view,
such as a finish from a cancelled attempt, is corrected by the next redraw of
any job, because nothing it wrote back is a source of truth. GitHub has no
conditional comment edit, so this is what keeps parallel jobs from losing each
other's rows or links. A reply that cannot be written only warns; it never
fails `start`, `link` or `finish`. Only a bot's comment is taken as an existing
reply, so a person cannot plant the marker, and a run link is drawn only when it
is a plain https URL.

Run the `start` calls for one command one after another, as separate steps of
one job. Two `start` calls running in parallel could both find no reply and
post two.

## Optional timeout parsing

Set `parse-timeout: "true"` to accept `--timeout N` before the optional final
`--focus`, where N is a whole number of minutes from 1 to 150:

```text
/test-e2e snapshots --timeout 120
/test-e2e snapshots --timeout 120 --focus "creates a snapshot"
```

The `timeout` output is empty when the option is absent and otherwise carries
the requested minutes for the caller to pass to its test runner. The parser
does not change a caller's default timeout. The option is disabled by default
for existing consumers. Invalid values report `malformed-timeout` or
`timeout-out-of-range`.

## Permissions

The calling job needs `checks: write` to create and complete the check-run, and
`pull-requests: read` to resolve the head SHA and base ref. Fork mode also reads
the commenter's repository permission through repository metadata. With the app
inputs, `start` also reads `finish-workflow`, which needs `contents: read`;
without it the check opens with `github-token`.

With `reply`, every job that runs `start`, `link` or `finish` needs
`pull-requests: write` for `github-token`, to post, react and edit. A finish job
without it keeps the reply at its last state.

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|       INPUT        |  TYPE  | REQUIRED |           DEFAULT            |                                                                                                                                        DESCRIPTION                                                                                                                                         |
|--------------------|--------|----------|------------------------------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
|    allow-forks     | string |  false   |          `"false"`           |                                                                    start mode. Allow fork pull requests <br>only when the commenter has write, <br>maintain, or admin repository permission. Disabled <br>by default.                                                                      |
|  allowed-targets   | string |  false   |         `"pro oss"`          |                                                                          start mode. Whitespace-separated target values accepted <br>when target-name is set. Each value <br>needs a matching action invocation.                                                                           |
|   app-client-id    | string |  false   |                              |                                          Optional client ID of a GitHub <br>App with checks: write. With app-private-key, <br>the check-run gets its own check <br>suite. Pass the same pair to <br>start and finish. Empty keeps github-token.                                            |
|  app-private-key   | string |  false   |                              |                                                                                                                          Optional private key for app-client-id.                                                                                                                           |
| author-association | string |  false   |                              |                              start mode. How the commenter relates <br>to the repository. Pass the github.event.comment.author_association <br>context. OWNER, MEMBER and COLLABORATOR may <br>run the command; anything else, including <br>empty, may not.                               |
|    build-result    | string |  false   |                              |                                                                                                         finish mode. Result of the build <br>job. Pass the matching needs result.                                                                                                          |
| check-name-prefix  | string |  false   |           `"e2e"`            |                                                                                         start mode. Prefix for the check-run <br>name; the filter and optional target <br>and focus are appended.                                                                                          |
|    check-run-id    | string |  false   |                              |                                                                                  finish and link modes. The id <br>returned by start mode. Empty is <br>not an error; it means no <br>check was opened.                                                                                    |
|      command       | string |  false   |        `"/test-e2e"`         |                                                                                                            Command word that must open the <br>comment, on its own first line.                                                                                                             |
|   comment-author   | string |  false   |                              |                                                                                                 start mode. Login of the commenter. <br>Pass the github.event.comment.user.login context.                                                                                                  |
|    comment-body    | string |  false   |                              |                                                                                                       start mode. The comment text. Pass <br>the github.event.comment.body context.                                                                                                        |
|     comment-id     | string |  false   |                              |                                                                                     start mode. Id of the command <br>comment, which the reply answers. Pass <br>the github.event.comment.id context.                                                                                      |
|    details-url     | string |  false   |                              |                                                                                                                 finish mode. Link target for the <br>completed check-run.                                                                                                                  |
|  finish-workflow   | string |  false   |     `"e2e-ginkgo.yaml"`      |                                                                            start mode. Workflow file that runs <br>finish. The app opens the check <br>only if that file passes both <br>app inputs to finish.                                                                             |
|    github-token    | string |  false   |   `"${{ github.token }}"`    |                                                                                                  Token for gh. The calling job <br>must grant checks: write and pull-requests: <br>read.                                                                                                   |
|     max-repeat     | string |  false   |            `"10"`            |                                                                                                    start mode. Maximum extra suite repeats <br>accepted by --repeat, from 1 to <br>10.                                                                                                     |
|      max-runs      | string |  false   |            `"5"`             |                                                                                                         start mode. Maximum independent runs accepted <br>by --runs, from 1 to 5.                                                                                                          |
|        mode        | string |   true   |                              |                                                                                                                            One of "start", "finish" or "link".                                                                                                                             |
|    parse-focus     | string |  false   |          `"false"`           |                                                                     start mode. Set to true to <br>split an optional trailing --focus expression <br>from the filter. Disabled by default <br>for existing consumers.                                                                      |
|    parse-repeat    | string |  false   |          `"false"`           |                                                  start mode. Set to true to <br>accept `--repeat N` (1 to max-repeat) before --focus: one <br>run whose suite repeats N extra <br>times. Disabled by default for existing <br>consumers.                                                   |
|     parse-runs     | string |  false   |          `"false"`           |                    start mode. Set to true to <br>accept `--runs N` (1 to max-runs) before --focus: N <br>independent runs, each with its own <br>check-run and concurrency key. Cannot be <br>combined with --repeat. Disabled by default <br>for existing consumers.                     |
|   parse-timeout    | string |  false   |          `"false"`           |                                                                          start mode. Set to true to <br>accept `--timeout N` (1 to 150 minutes) before --focus. Disabled <br>by default for existing consumers.                                                                            |
|     pr-number      | string |  false   |                              |                                                                                                     start mode. Pull request number. Pass <br>the github.event.issue.number context.                                                                                                       |
|       reply        | string |  false   |          `"false"`           | start mode. Set to true to <br>react to the command comment and <br>answer it with one reply that <br>links each run and shows its <br>result. Needs comment-id, and pull-requests: write <br>for github-token in every job that <br>runs start, link or finish. Disabled <br>by default.  |
|        repo        | string |  false   | `"${{ github.repository }}"` |                                                                                                                               Repository in owner/name form.                                                                                                                               |
| report-conclusion  | string |  false   |                              |                                                                      finish mode. What the test run <br>declared about itself, parsed from its <br>report. The only input that can <br>produce a neutral conclusion.                                                                       |
|       run-id       | string |  false   |                              |                                                                                               start mode. Used to build the <br>check-run details link. Pass the github.run_id <br>context.                                                                                                |
|     run-label      | string |  false   |                              |                                                                                   start mode. Short name for this <br>invocation's runs in the reply, such <br>as "Pro". Defaults to check-name-prefix.                                                                                    |
|      run-url       | string |  false   |                              |                                                      link mode. URL of the run <br>dispatched for check-run-id. Stored on the <br>check, so link edits the check: <br>pass the same app inputs as <br>start when the app opened it.                                                        |
|     server-url     | string |  false   |    `"https://github.com"`    |                                                                                        Base URL for the check-run details <br>link and the reply's links. Pass <br>the github.server_url context.                                                                                          |
|    suite-result    | string |  false   |                              |                                                                                                         finish mode. Result of the suite <br>job. Pass the matching needs result.                                                                                                          |
|      summary       | string |  false   |                              |                                                                                             finish mode. Markdown body for the <br>completed check-run. Defaults to the two <br>job results.                                                                                               |
|    target-name     | string |  false   |                              |                                                   start mode. Target represented by this <br>invocation. Setting it enables --target parsing; <br>a different explicit target returns target-not-selected <br>without opening a check.                                                     |

<!-- AUTO-DOC-INPUT:END -->

## Outputs

<!-- AUTO-DOC-OUTPUT:START - Do not remove or modify this section -->

|     OUTPUT      |  TYPE  |                                                                                                                                                                                                                                       DESCRIPTION                                                                                                                                                                                                                                       |
|-----------------|--------|-----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
|      args       | string |                                                                                                                                                                                                                Raw argument string that followed the <br>command word.                                                                                                                                                                                                                  |
|    base-ref     | string |                                                                                                                                                                                                 Resolved base branch of the pull <br>request. The event does not carry <br>it either.                                                                                                                                                                                                   |
|   check-name    | string |                                                                                                                                                                                                            Display name of the check-run, sanitized <br>and length-bounded.                                                                                                                                                                                                             |
|  check-run-id   | string |                                                                                                                                                                                             Id of the opened check-run. Empty <br>when nothing was opened; gate the <br>finish job on it.                                                                                                                                                                                               |
|   conclusion    | string |                                                                                                                                                                                                                  finish mode. The conclusion that was <br>published.                                                                                                                                                                                                                    |
| concurrency-key | string |                                                                                                    The pull request number plus the <br>domain-separated request identity, reduced to a <br>lowercase slug and an eight-character digest. <br>Safe to interpolate into a concurrency <br>group. Distinct pull requests, filters, focuses, <br>and targets do not share a <br>group.                                                                                                     |
|     filter      | string |                                                                                                                                                                                              Argument string with whitespace normalized. This <br>is what to pass to the <br>test runner.                                                                                                                                                                                               |
|      focus      | string |                                                                                                                                                                            Optional focus expression following --focus. One <br>outer quote pair is removed only <br>when it encloses the whole expression.                                                                                                                                                                             |
|    head-ref     | string |                                                                                                                                         Resolved head BRANCH of the pull <br>request. Needed by a caller that <br>dispatches the work to a non-privileged <br>run, because `gh workflow run --ref` takes a branch <br>or tag and never a SHA.                                                                                                                                           |
|    head-sha     | string |                                                                                                                                                                                                     Resolved head commit of the pull <br>request. The event does not carry <br>it.                                                                                                                                                                                                      |
|     is-fork     | string |                                                                                                                                                    start mode. "true" when the pull <br>request comes from another repository, "false" <br>for a same-repository pull request, and <br>empty when no pull request was <br>resolved.                                                                                                                                                     |
|     matched     | string |                                                                                                                                                                                                               "true" when the comment opened with <br>the command word.                                                                                                                                                                                                                 |
|     reason      | string | Why the command will not run: <br>fork, rerun-not-allowed, insufficient-permission, permission-unreadable, empty-filter, malformed-filter, <br>malformed-focus, malformed-target, invalid-target, malformed-repeat, repeat-out-of-range, malformed-runs, <br>runs-out-of-range, repeat-and-runs, malformed-timeout, timeout-out-of-range, target-not-selected, not-a-pull-request, <br>pull-request-closed, pull-request-unreadable, or check-run-not-created. Empty when <br>it will.  |
| reason-guidance | string |                                                                                                                                                                         start mode. Presentation-ready next step for <br>reason. Empty when the command will <br>run or this invocation was not <br>selected.                                                                                                                                                                           |
|  reason-title   | string |                                                                                                                                                                             start mode. Presentation-ready title for reason. <br>Empty when the command will run <br>or this invocation was not selected.                                                                                                                                                                               |
|     repeat      | string |                                                                                                                                                                                       start mode. N from --repeat, for <br>the caller to pass to its <br>test runner. Empty when not requested.                                                                                                                                                                                         |
|      runs       | string |                                                                                                                      start mode. JSON array with one <br>{check-run-id, concurrency-key, check-name} per run to <br>dispatch; one entry without --runs, empty <br>when nothing was opened. check-run-id, concurrency-key <br>and check-name name the first entry.                                                                                                                       |
|   should-run    | string |                                                                                                                                   The caller's execution gate. "true" only <br>when a check-run was actually opened. <br>Forks are refused unless allow-forks is <br>true and the commenter has write-level <br>permission. Read reason when false.                                                                                                                                     |
|     target      | string |                                                                                                                                                                                                 Optional target following --target. Empty means <br>no explicit target was requested.                                                                                                                                                                                                   |
|     timeout     | string |                                                                                                                                                                                    start mode. Minutes from --timeout, for <br>the caller to pass to its <br>test runner. Empty when not requested.                                                                                                                                                                                     |

<!-- AUTO-DOC-OUTPUT:END -->

## Usage

```yaml
name: Test command

on:
  issue_comment:
    types: [created]

permissions:
  checks: write
  pull-requests: read
  contents: read

jobs:
  prepare:
    # Cheap pre-filter so the job does not start for every comment in the repo.
    if: github.event.issue.pull_request && startsWith(github.event.comment.body, '/test-e2e')
    runs-on: ubuntu-latest
    outputs:
      should-run: ${{ steps.cmd.outputs.should-run }}
      filter: ${{ steps.cmd.outputs.filter }}
      head-sha: ${{ steps.cmd.outputs.head-sha }}
      base-ref: ${{ steps.cmd.outputs.base-ref }}
      key: ${{ steps.cmd.outputs.concurrency-key }}
      check-run-id: ${{ steps.cmd.outputs.check-run-id }}
    steps:
      - uses: loft-sh/github-actions/.github/actions/comment-triggered-check@comment-triggered-check/v2
        id: cmd
        with:
          mode: start
          comment-body: ${{ github.event.comment.body }}
          comment-author: ${{ github.event.comment.user.login }}
          author-association: ${{ github.event.comment.author_association }}
          pr-number: ${{ github.event.issue.number }}
          run-id: ${{ github.run_id }}
          server-url: ${{ github.server_url }}

  suite:
    needs: [prepare]
    if: needs.prepare.outputs.should-run == 'true'
    runs-on: ubuntu-latest
    # This is the deduplication. A second identical command supersedes this run,
    # and the finish job below still closes the superseded check-run.
    concurrency:
      group: comment-triggered-check-suite-${{ needs.prepare.outputs.key }}
      cancel-in-progress: true
    outputs:
      check-conclusion: ${{ steps.run.outputs.check-conclusion }}
    steps:
      # Replace this placeholder with the suite. It must test head-sha and emit
      # one of success, failure, neutral, cancelled, or timed_out.
      - id: run
        run: echo "check-conclusion=success" >> "$GITHUB_OUTPUT"

  finish:
    needs: [prepare, suite]
    if: always() && needs.prepare.outputs.check-run-id != ''
    runs-on: ubuntu-latest
    steps:
      - uses: loft-sh/github-actions/.github/actions/comment-triggered-check@comment-triggered-check/v2
        with:
          mode: finish
          check-run-id: ${{ needs.prepare.outputs.check-run-id }}
          report-conclusion: ${{ needs.suite.outputs.check-conclusion }}
          suite-result: ${{ needs.suite.result }}
          details-url: ${{ github.server_url }}/${{ github.repository }}/actions/runs/${{ github.run_id }}
```

A caller with a separate build job adds it to `needs` and passes
`build-result: ${{ needs.build.result }}`, which lets a cancelled build be
reported as `cancelled` rather than falling into the catch-all.

The `finish` job needs every job whose result it reads, and it needs the id
guard because `prepare` legitimately opens no check-run for a comment that was
not a command, an unauthorized commenter, or a fork. It must also stay on
`always()`: closing the check when the suite was cancelled is what keeps a
superseded run from leaving one open.

## What happens if `finish` cannot publish

If GitHub accepts the `start` POST but returns an unreadable response or no
check-run id, `start` emits `should-run=false` and the caller does not start the
suite. It cannot close a check-run whose id GitHub did not return. That API
contract failure can therefore leave an `in_progress` check that must be closed
by hand; recovering it automatically would require reintroducing check-run
discovery and reconciliation state.

The PATCH is retried a few times, because this is the last chance to close the
check-run and a transient API failure is the likely cause. If every attempt
fails, or the runner is lost before the job runs at all, the check-run stays
`in_progress` and nothing reconciles it. That is an accepted residual risk
rather than an oversight: the alternative was a reconciliation pass on the next
command, and it cost three API calls plus a state machine whose own failure
modes were worse than the problem.

It matters because anything waiting on all of a commit's check-runs, including
`auto-approve-bot-prs`, waits on a stuck one indefinitely.

The recovery path is **"Re-run failed jobs"**, not "Re-run all jobs". The
narrow one re-runs `finish` alone and reuses the check-run id from `prepare`,
whose outputs are preserved; the broad one runs `start` again and opens a
second check-run for the same filter. The error message names the distinction.

## Reporting failures to the author

Apart from the opt-in `reply`, the action posts no comments. It emits the machine-readable
`reason` plus presentation-ready `reason-title` and `reason-guidance`, which
keeps it usable by repositories that surface results differently. Pair it with
`sticky-pr-comment` when the caller wants a comment.

Render a refusal when `reason` is non-empty and is not
`target-not-selected`. That value is silent routing state for an invocation
that did not own the requested target.

`reason` values: `fork`, `rerun-not-allowed`, `insufficient-permission`,
`permission-unreadable`, `empty-filter`, `malformed-filter`, `malformed-focus`,
`malformed-target`, `invalid-target`, `malformed-repeat`, `repeat-out-of-range`,
`malformed-runs`, `runs-out-of-range`, `repeat-and-runs`, `target-not-selected`,
`not-a-pull-request`, `pull-request-closed`, `pull-request-unreadable`,
`check-run-not-created`. Empty when the command will
run. For refusals, `reason-title` and `reason-guidance` contain text suitable
for a comment.

`malformed-filter` means the filter's parentheses do not balance. Callers wrap
the filter and append guards, `(<filter>) && !x`; an unmatched `)` ends that
wrapper, and since Ginkgo binds `&&` tighter than `||`, `a) || x` would place
`x` outside the guard.

`malformed-filter` also means Ginkgo cannot parse the filter, for example a
key-value label written without a set operation (`feature: snapshots` instead of
`feature: containsAny snapshots`). Start mode sets up Go and builds a small
checker from `src/labelfilter`, which calls Ginkgo's own `types.ParseLabelFilter`
on the bare filter and on the wrapped form `(<filter>)`, because some targets run
one and some the other. A filter that fails only when wrapped, such as the
unclosed regex `/snapshots`, gets a hint to close it with `/`. Ginkgo's reason
quotes what the commenter typed, so it goes to the run log and not into
`reason-guidance`. A failed Go setup, a failed build or a broken checker only
logs a warning, so it cannot refuse every command.

The parse check arrived in `v2`, because start mode now downloads Go and the
checker's modules, which needs network egress. `v1` does not check the parse.
Setting up Go also changes the rest of the job. It puts the checker's Go
version and `~/go/bin` first on `PATH` and writes `GOTOOLCHAIN=local` to
`GITHUB_ENV`, even when the setup fails. A later step that needs a newer Go
then fails with `go.mod requires go >= ...`. Run start mode in its own job, or
set up your Go version after start mode and set `GOTOOLCHAIN` yourself. The
build has a 120-second limit, so a stalled module proxy cannot hang the job.
