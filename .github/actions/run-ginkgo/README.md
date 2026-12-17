# Run Ginkgo Tests

Execute Ginkgo tests with directory or label-based filtering and JSON failure
reporting. Handles Ginkgo CLI installation, argument construction, and
markdown summary generation.

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|           INPUT            |  TYPE  | REQUIRED |         DEFAULT         |                                                                 DESCRIPTION                                                                 |
|----------------------------|--------|----------|-------------------------|---------------------------------------------------------------------------------------------------------------------------------------------|
|      additional-args       | string |  false   |                         |                                          Extra arguments passed to the test <br>binary (after --)                                           |
|  additional-ginkgo-flags   | string |  false   |                         |                                Extra ginkgo CLI flags (e.g. -v, --skip-package=linters, --show-node-events)                                 |
| empty-selection-conclusion | string |  false   |                         |    Opt in to report-derived outputs and <br>choose the conclusion when the test <br>selection matches no specs: neutral or <br>failure.     |
|  fail-on-derived-failure   | string |  false   |        `"false"`        | Set to 'true' to fail the <br>action when the report-derived conclusion is <br>failure or timed_out. Requires empty-selection-conclusion.   |
|       flake-attempts       | string |  false   |          `"1"`          |    Attempts a failing spec gets before <br>it is reported failed. Use 2 <br>only where a flake must not <br>redden the job. See README.     |
|        ginkgo-focus        | string |  false   |                         |          Ginkgo focus regex used to narrow <br>matching specs. A failed-only rerun focus <br>takes precedence on rerun attempts.            |
|        ginkgo-label        | string |  false   |                         |                           Ginkgo label filter expression. When set, <br>adds --label-filter and -r (recursive).                             |
|        github-token        | string |  false   | `"${{ github.token }}"` |                               GitHub token for the gh CLI <br>to fetch job details during report <br>upload.                                |
|           procs            | string |  false   |          `"8"`          |                                                     Number of parallel Ginkgo processes                                                     |
|       reports-bucket       | string |  false   |                         |                                         GCS bucket name for uploading the <br>Ginkgo JSON report.                                           |
|     rerun-failed-only      | string |  false   |        `"false"`        |                    Set to 'true' to narrow a <br>re-run to the previous attempt's failures. <br>Requires upload-report.                     |
|          test-dir          | string |  false   |      `"e2e-next"`       |                                                      Directory containing test suites                                                       |
|          timeout           | string |  false   |         `"60m"`         |                                                             Ginkgo test timeout                                                             |
|       upload-report        | string |  false   |        `"false"`        | Set to 'true' to upload the <br>Ginkgo JSON report to GCS after <br>the test run. Requires reports-bucket and <br>workflow-file to be set.  |
|       workflow-file        | string |  false   |                         |                 Workflow file name (e.g. e2e-ginkgo.yaml) used as <br>the GCS path segment and report <br>metadata field.                   |

<!-- AUTO-DOC-INPUT:END -->

## Outputs

<!-- AUTO-DOC-OUTPUT:START - Do not remove or modify this section -->

|      OUTPUT      |  TYPE  |                                                            DESCRIPTION                                                             |
|------------------|--------|------------------------------------------------------------------------------------------------------------------------------------|
| check-conclusion | string | Conclusion derived from the Ginkgo report: <br>success, failure, neutral, or timed_out. Empty <br>when no readable report exists.  |
|  check-summary   | string |                                 Explanation for an empty selection; empty <br>for other outcomes.                                  |
| failure-summary  | string |                                              Markdown-formatted test results summary                                               |
|  focused-rerun   | string |                           'true' when this run was narrowed <br>to the previous attempt's failed specs                             |

<!-- AUTO-DOC-OUTPUT:END -->

## Usage

```yaml
- uses: loft-sh/github-actions/.github/actions/run-ginkgo@run-ginkgo/v1
  with:
    test-dir: e2e-next
    ginkgo-label: "networking"
    additional-args: "--vcluster-image=ghcr.io/loft-sh/vcluster:latest --teardown=false"
```

## Narrowing a run with a focus

Set `ginkgo-focus` to a Go regular expression when a label identifies the suite
but only particular specs should run. Ginkgo applies the label filter and focus
together, so focus can only narrow the label selection. Whitespace inside the
regular expression is significant.

```yaml
- uses: loft-sh/github-actions/.github/actions/run-ginkgo@run-ginkgo/v1
  with:
    test-dir: e2e-next
    ginkgo-label: "snapshots"
    ginkgo-focus: "creates a snapshot"
```

An invalid expression is rejected when Ginkgo starts. If a valid expression
matches no specs, the action fails instead of reporting a green zero-spec run.
If it selects specs that all skip themselves at run time, such as a `BeforeAll`
that finds the run lacks what they need, the same rule applies, and the error
names the skip message instead of saying the focus matched nothing.
Reports from focused runs carry `focused_rerun=true` metadata so downstream
full-suite statistics can exclude them; the existing metadata key is retained
for compatibility even when the focus was requested directly.

## Publishing a check result

`check-conclusion` maps the generated Ginkgo report to `success`, `failure`,
`neutral`, or `timed_out`. When the report is missing or unreadable, the
output stays empty so the caller can fall back to the job result.

Conclusion derivation is opt-in so existing callers keep exactly the same
execution path. Set `empty-selection-conclusion` to `neutral` or `failure` to
enable it. For hand-written filters, use `failure` so Ginkgo selecting no specs
cannot look successful. Use `neutral` when an empty selection is expected, such
as one leg of a multi-tree focused run. `check-summary` explains the empty
selection. By default, the outputs do not by themselves determine whether the
action fails; Ginkgo's exit status and the existing focused-empty guard still
apply. Set `fail-on-derived-failure` to `true` when any report-derived `failure`
or `timed_out` conclusion should also fail the action. It accepts exactly `true`
or `false`; any other value warns and is treated as `true` to fail closed.
Setting it without `empty-selection-conclusion` warns and leaves enforcement
disabled.

```yaml
- name: Run Ginkgo tests
  id: ginkgo
  uses: loft-sh/github-actions/.github/actions/run-ginkgo@run-ginkgo/v1
  with:
    ginkgo-label: "snapshots"
    empty-selection-conclusion: failure
    fail-on-derived-failure: "true"

- name: Publish result
  if: always()
  run: echo "${{ steps.ginkgo.outputs.check-conclusion }}"
```

When enforcement is enabled, downstream steps that consume the outputs need
`if: always()` or the caller must handle the action failure with
`continue-on-error: true`.

## Re-running only the failed specs

With `rerun-failed-only: "true"`, hitting **Re-run failed jobs** in the GitHub UI
runs only the specs that did not pass in the previous attempt, instead of the
whole suite. The head SHA is unchanged across attempts, so the specs that passed
in attempt 1 already passed on the exact commit under test.

```yaml
- uses: loft-sh/github-actions/.github/actions/run-ginkgo@run-ginkgo/v1
  with:
    test-dir: e2e
    upload-report: "true"
    rerun-failed-only: "true"
    reports-bucket: ${{ vars.E2E_INSIGHTS_BUCKET }}
    workflow-file: e2e-ginkgo.yaml
```

It reads the previous attempt's report from
`gs://<reports-bucket>/<repo>/<workflow-file>/<run_id>/<attempt-1>/*.json`, so
**`upload-report: "true"` is a prerequisite** — without it nothing ever publishes the
report this reads and the re-run is never narrowed (the action emits a `::warning::`
for that combination). It also needs an authenticated `gcloud` earlier in the job.
Every attempt uploads its own report, so attempt 3 narrows down to what attempt 2
left failing.

The unit of the re-run is the **top-level container** of each failed spec, not the
spec itself. `SpecReport.MarshalJSON` drops `IsInOrderedContainer`, so the report
cannot tell whether a spec sits in an `Ordered` container, and re-running an ordered
spec on its own would skip the siblings it depends on.

Ginkgo matches `--focus` against `<SuiteDescription> <container texts> <It text>`,
compiled with Go's `regexp`. The expression is one anchored `^…$` alternative per
spec sharing a failed container — every spec's exact full text, escaped for RE2 and
joined with `|`. Anchoring each spec rather than prefix-matching the container is
what keeps `Node Profiles` from also pulling in `Node Profiles - selection precedence`.
The `focused-rerun` output is `true` when the narrowing was applied.

It falls back to a full run, with a `::notice::` explaining why, when:

- this is the first attempt of the run;
- no report from the previous attempt is in the bucket, or it cannot be parsed —
  `upload-report.sh` is `continue-on-error`, so a half-written report is normal;
- the previous attempt failed without any failed spec (build or infra failure);
- a suite setup/teardown node (`BeforeSuite`, `AfterSuite`, …) failed, which
  makes a spec-level focus meaningless;
- the previous attempt did not complete — it carries `SpecialSuiteFailureReasons`
  (interrupt, suite timeout) or ran with `--fail-fast`. Ginkgo marks never-executed
  specs `skipped`, indistinguishable in the report from a deliberate skip, so
  narrowing would permanently drop specs that ran in neither attempt.

Note that the report and the summary of a focused re-run only cover the specs that
were re-run; the uploaded report carries `focused_rerun=true` in its GCS metadata so
downstream flakiness stats can exclude it.

**Matrix jobs:** every `*.json` under the previous attempt's prefix is merged, one per
matrix leg, so a leg receives the union of all legs' failures and re-runs the part of
it that exists in its own spec tree. If that intersection is empty — an unrelated
suite, or a leg whose own attempt-1 report never uploaded — Ginkgo would exit 0 having
run nothing, so `generate-summary.sh` fails the job when a focused re-run matches zero
specs. (`--fail-on-empty` is not used for this: Ginkgo applies it per suite, so it
would fail every suite in a `-r` run that the focus legitimately does not target.)

## Absorbing an infra flake

`flake-attempts: 2` lets ginkgo retry a spec that failed before reporting it
failed. Ginkgo retries **only that spec**, so the cost is one spec's runtime
rather than a re-run of the whole job.

Default is `1`, which adds no flag at all — ginkgo's own default — so the input
is inert for every caller that does not set it.

Set it to `2` where an infra flake must not redden the job and a human is not
watching: the canonical case is the dependency-bump PR that gates a release cut,
where one flaky spec out of ~190 has stalled a cut for two hours. Leave it at `1`
everywhere the signal has to stay honest — on a normal PR a retry that hides a
real intermittent failure is worse than a red run.

Retried specs are not hidden. Ginkgo reports a spec that passed on a retry as
`State: passed`, so without its own count it would be indistinguishable from a
clean pass; the summary tracks them separately:

```text
📊 Executed: 190/190 tests
✅ All tests passed (190/190), 1 only on a retry
🔁 Flaked (passed on retry): 1
```

The count uses the same predicate as ginkgo's `CountOfFlakedSpecs`
(`passed && MaxFlakeAttempts > 1 && NumAttempts > 1`), so it matches the
`N Flaked` line ginkgo prints itself.

A value that is not an integer >= 1 is rejected with a warning and the run
proceeds without retries, rather than being forwarded to ginkgo, which would only
reject it after the whole suite had been set up.

## Testing

```bash
make test-run-ginkgo
```

Runs the bats suites in `test/` against the shell scripts in `src/`, plus the Go
suite in `test/focus/`.

The Go suite exists because asserting on the focus regex as a string cannot catch an
escaping or anchoring mistake. It runs `resolve-rerun-focus.sh` against a fixture,
compiles the resulting expression with `regexp` (what Ginkgo does in
`internal/focus.go`), and replays every spec through it to assert that the selected
set is exactly the failed containers — no failure dropped, no neighbouring container
pulled in.
