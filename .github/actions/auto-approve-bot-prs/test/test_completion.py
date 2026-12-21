"""Offline policy and transport regression tests for completion-driven approval."""

import copy
import importlib.util
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

spec = importlib.util.spec_from_file_location(
    "completion", Path(__file__).parents[1] / "src/on-ci-completion.py")
completion = importlib.util.module_from_spec(spec)
spec.loader.exec_module(completion)

REPO = "loft-sh/example"
SHA = "a" * 40
E2E = "E2E Tests"
E2E_GATE = frozenset({E2E})


def check(name="build", conclusion="success", app=15368, id=1, status="completed", run=1):
    return {"name": name, "conclusion": conclusion, "app": {"id": app},
            "id": id, "status": status, "started_at": "2026-11-17T10:00:00Z",
            "details_url": f"https://github.com/{REPO}/actions/runs/{run}/job/{id}"}


def bot_pass():
    return {**check("qa-review", id=5), "external_id": "qa-review-gate:bot"}


class FakeGitHub:
    def __init__(self):
        self.pr = {"number": 123, "state": "open", "draft": False, "mergeable": True,
                   "user": {"login": "loft-bot"}, "labels": [],
                   "head": {"sha": SHA, "ref": "backport/release-5.0/pr-1",
                            "repo": {"full_name": REPO}},
                   "base": {"ref": "release-5.0", "sha": "b" * 40,
                            "repo": {"full_name": REPO}}}
        self.protection = {"enabled": True, "required_status_checks": {
            "enforcement_level": "non_admins", "contexts": ["build"],
            "checks": [{"context": "build", "app_id": 15368}]}}
        self.rules = []
        self.runs = [check(), bot_pass()]
        self.statuses = []
        self.reviews = []
        self.writes = []
        self.pr_reads = 0
        self.mutate = lambda pr: None
        self.fail_path = None
        self.login = "approver"
        # Workflow runs by id. Run 1 is the pull_request suite on the head; run 2 a
        # workflow_dispatch of the same workflow, such as a filtered /test-e2e run.
        self.workflow_runs = {"1": {"event": "pull_request", "head_sha": SHA, "created_at": "2026-11-17T09:50:00Z"},
                              "2": {"event": "workflow_dispatch", "head_sha": SHA, "created_at": "2026-11-17T09:55:00Z"}}
        self.run_reads = []
        # Issue events on the PR, which carry base_ref_changed when it is retargeted.
        self.events = []
        self.event_reads = 0
        # Job records by id. By default a job is the one each check run's details_url
        # names, and its record names that check run as its own, as GitHub Actions does.
        self.jobs = {}
        self.job_reads = []

    def job(self, job_id):
        if job_id in self.jobs:
            return copy.deepcopy(self.jobs[job_id])
        for c in self.runs:
            url = c.get("details_url") or ""
            if url.endswith(f"/job/{job_id}"):
                return {"id": int(job_id), "run_id": int(url.split("/actions/runs/")[1].split("/")[0]),
                        "head_sha": SHA, "check_run_url": f"https://api.github.com/repos/{REPO}/check-runs/{c['id']}"}
        raise AssertionError(f"unexpected job: {job_id}")

    def api(self, path, payload=None, paginate=False):
        if self.fail_path and self.fail_path in path:
            raise RuntimeError("API unavailable")
        if path.startswith(f"repos/{REPO}/actions/jobs/"):
            job_id = path.rsplit("/", 1)[1]
            self.job_reads.append(job_id)
            return self.job(job_id)
        if path.startswith(f"repos/{REPO}/actions/runs/"):
            run_id = path.rsplit("/", 1)[1]
            self.run_reads.append(run_id)
            return copy.deepcopy(self.workflow_runs[run_id])
        if path == f"repos/{REPO}/branches/release-5.0":
            return {"protection": self.protection}
        if path.endswith("/reviews") and payload:
            self.writes.append(payload)
            review = {"id": len(self.reviews) + 1, "user": {"login": "approver"},
                      "state": "APPROVED", "commit_id": payload["commit_id"]}
            self.reviews.append(review)
            return review
        if path.endswith("/pulls/123"):
            self.pr_reads += 1
            if self.pr_reads > 1:
                self.mutate(self.pr)
            return copy.deepcopy(self.pr)
        if path == "user":
            return {"login": self.login}
        raise AssertionError(f"unexpected API path: {path}")

    def items(self, path, key=None):
        if self.fail_path and self.fail_path in path:
            raise RuntimeError("API unavailable")
        if "/rules/branches/" in path:
            return self.rules
        if "/check-runs?" in path:
            return self.runs
        if "/statuses?" in path:
            return self.statuses
        if path == f"repos/{REPO}/issues/123/events?per_page=100":
            self.event_reads += 1
            return copy.deepcopy(self.events)
        if "/reviews?" in path:
            return self.reviews
        if "/commits/" in path and "/pulls?" in path:
            return [{"number": 123}]
        if "/pulls?state=open" in path:
            return [{"number": 123}]
        raise AssertionError(f"unexpected list path: {path}")


class CompletionTests(unittest.TestCase):
    def setUp(self):
        printer = patch("builtins.print")
        printer.start()
        self.addCleanup(printer.stop)
        sleeper = patch.object(completion.time, "sleep")
        sleeper.start()
        self.addCleanup(sleeper.stop)
        self.api = FakeGitHub()
        self.event = {"action": "completed", "workflow_run": {
            "event": "pull_request", "status": "completed", "head_sha": SHA,
            "head_branch": "backport/release-5.0/pr-1",
            "head_repository": {"full_name": REPO}, "pull_requests": []}}

    def evaluate(self):
        completion.evaluate(self.api, self.api, REPO, self.event, {"loft-bot"}, {"manual"})

    def reconcile(self):
        completion.reconcile(self.api, self.api, REPO, {"loft-bot"}, {"manual", "backport-ai-resolved"})

    def test_reconcile_recovers_after_last_completion_api_error(self):
        self.api.fail_path = "/check-runs?"
        with self.assertRaises(RuntimeError):
            self.evaluate()
        self.api.fail_path = None
        self.reconcile()
        self.assertEqual(len(self.api.writes), 1)

    def test_reconcile_skips_label_and_non_green_checks(self):
        for label, runs in [([{"name": "backport-ai-resolved"}], [check()]),
                            ([], [check(conclusion="failure")]),
                            ([], [check(status="queued", conclusion=None)])]:
            with self.subTest(label=label, runs=runs):
                self.api.pr["labels"] = label
                self.api.runs = runs
                self.reconcile()
                self.assertEqual(self.api.writes, [])

    def test_backport_hold_label_is_always_a_skip_label(self):
        self.assertEqual(completion.skip_labels(""), {"backport-needs-review"})
        self.assertEqual(completion.skip_labels(" Backport-AI-Resolved , hold "),
                         {"backport-ai-resolved", "hold", "backport-needs-review"})
        self.api.pr["labels"] = [{"name": "Backport-Needs-Review"}]
        completion.reconcile(self.api, self.api, REPO, {"loft-bot"}, completion.skip_labels(""))
        self.assertEqual(self.api.writes, [])

    def test_only_a_head_with_the_gate_bot_pass_is_approved(self):
        def qa(external_id, id=5, app=15368):
            return {**check("qa-review", id=id, app=app), "external_id": external_id}
        cases = [("bot pass", [qa("qa-review-gate:bot")], 1),
                 ("bot pass graded against a base", [qa("qa-review-gate:bot^release-5.0")], 1),
                 ("no gate in this repo", [], 0),
                 ("another app's run is not the gate", [qa("qa-review-gate:scope", app=99)], 0),
                 ("a person's push, out of scope", [qa("qa-review-gate:scope^release-5.0")], 0),
                 ("override", [qa("qa-review-gate:override")], 0),
                 ("panel verdict, no external id", [qa("")], 0),
                 ("override after the bot pass", [qa("qa-review-gate:bot"), qa("qa-review-gate:override", id=6)], 0)]
        for name, qa_runs, approvals in cases:
            with self.subTest(name):
                self.api = FakeGitHub()
                self.api.runs = [check()] + qa_runs
                self.evaluate()
                self.assertEqual(len(self.api.writes), approvals)

    def test_missing_qa_gate_warns_with_remedy(self):
        self.api.runs = [check()]
        self.api.rules = [{"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": "qa-review", "integration_id": 15368}]}}]
        with patch("builtins.print") as printer:
            self.evaluate()
        self.assertEqual(self.api.writes, [])
        self.assertTrue(any("::warning::" in call.args[0] and
                            "add the qa-review gate to the repository" in call.args[0]
                            for call in printer.call_args_list))

    def test_reconcile_existing_approval_is_noop(self):
        self.reconcile()
        self.reconcile()
        self.assertEqual(len(self.api.writes), 1)

    def test_reconcile_continues_after_candidate_error(self):
        original = self.api.api
        def read(path, payload=None, paginate=False):
            if path.endswith('/pulls/124'):
                raise RuntimeError('unavailable')
            return original(path, payload, paginate)
        self.api.api = read
        with patch.object(self.api, 'items', wraps=self.api.items) as items:
            items.side_effect = lambda path, key=None: ([{'number': 124}, {'number': 123}]
                if '/pulls?state=open' in path else items._mock_wraps(path, key))
            with self.assertRaises(RuntimeError):
                self.reconcile()
        self.assertEqual(len(self.api.writes), 1)

    def test_green_completion_approves_exact_sha_and_duplicate_is_noop(self):
        self.evaluate()
        self.evaluate()
        self.assertEqual(len(self.api.writes), 1)
        self.assertEqual(self.api.writes[0]["commit_id"], SHA)
        self.assertEqual(self.api.pr_reads, 3)

    def test_missing_pending_failed_cancelled_and_unknown_conclusions_block(self):
        for runs in ([], [check(status="queued", conclusion=None)],
                     *([check(conclusion=c)] for c in ("failure", "timed_out", "cancelled", "stale", None))):
            with self.subTest(runs=runs):
                self.api.runs = runs
                self.evaluate()
                self.assertEqual(self.api.writes, [])

    def test_wrong_app_cannot_satisfy_requirement(self):
        self.api.runs = [check(app=99)]
        self.evaluate()
        self.assertEqual(self.api.writes, [])

    def test_optional_failure_does_not_gate(self):
        self.api.runs.append(check("optional e2e", "failure", id=2))
        self.evaluate()
        self.assertEqual(len(self.api.writes), 1)

    def test_skipped_rerun_cannot_hide_failure_but_successful_rerun_can(self):
        self.api.runs = [check(conclusion="failure"), check(conclusion="skipped", id=2), bot_pass()]
        self.evaluate()
        self.assertEqual(self.api.writes, [])
        self.api.runs.append(check(id=3))
        self.evaluate()
        self.assertEqual(len(self.api.writes), 1)

    def test_pending_rerun_cannot_reuse_previous_success(self):
        self.api.runs.append(check(status="queued", conclusion=None, id=2))
        self.evaluate()
        self.assertEqual(self.api.writes, [])

    def test_current_eligibility_is_required(self):
        changes = [lambda p: p.update(state="closed"), lambda p: p.update(draft=True),
                   lambda p: p["user"].update(login="human"),
                   lambda p: p["head"].update(sha="c" * 40),
                   lambda p: p["head"].update(ref="renovate/deps"),
                   lambda p: p["head"]["repo"].update(full_name="fork/example"),
                   lambda p: p.update(labels=[{"name": "MANUAL"}]),
                   lambda p: p.update(mergeable=False), lambda p: p.update(mergeable=None)]
        for change in changes:
            with self.subTest(change=change):
                self.api = FakeGitHub()
                change(self.api.pr)
                self.evaluate()
                self.assertEqual(self.api.writes, [])

    def test_unknown_mergeability_retries_and_approves_when_ready(self):
        self.api.pr["mergeable"] = None
        self.api.mutate = lambda pr: pr.update(mergeable=True)
        self.evaluate()
        self.assertEqual(len(self.api.writes), 1)
        self.assertEqual(self.api.pr_reads, 3)

    def test_unknown_mergeability_exhausts_retry_budget(self):
        self.api.pr["mergeable"] = None
        self.evaluate()
        self.assertEqual(self.api.pr_reads, 10)
        self.assertEqual(self.api.writes, [])

    def test_ineligible_candidate_is_logged(self):
        self.api.pr["labels"] = [{"name": "manual"}]
        with patch("builtins.print") as printer:
            self.evaluate()
        printer.assert_called_with("PR #123: skip: not eligible")

    def test_change_during_mergeability_retry_blocks_approval(self):
        self.api.pr["mergeable"] = None
        self.api.mutate = lambda pr: pr["head"].update(sha="c" * 40)
        self.evaluate()
        self.assertEqual(self.api.writes, [])

    def test_racing_head_base_author_or_labels_block(self):
        for change in (lambda p: p["head"].update(sha="c" * 40),
                       lambda p: p["base"].update(sha="c" * 40),
                       lambda p: p["base"].update(ref="main"),
                       lambda p: p["user"].update(login="human"),
                       lambda p: p.update(labels=[{"name": "manual"}])):
            with self.subTest(change=change):
                self.api = FakeGitHub()
                self.api.mutate = change
                self.evaluate()
                self.assertEqual(self.api.writes, [])

    def test_non_pr_fork_and_non_backport_events_skip_without_reads(self):
        for field, value in (("event", "push"), ("status", "in_progress"),
                             ("head_branch", "renovate/deps"),
                             ("head_repository", {"full_name": "fork/example"})):
            with self.subTest(field=field):
                event = copy.deepcopy(self.event)
                event["workflow_run"][field] = value
                completion.evaluate(self.api, self.api, REPO, event, {"loft-bot"}, set())
                self.assertEqual(self.api.pr_reads, 0)

    def test_ruleset_requirements_are_added_to_classic_protection(self):
        self.api.rules = [{"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": "lint", "integration_id": 15368}]}}]
        self.evaluate()
        self.assertEqual(self.api.writes, [])
        self.api.runs.append(check("lint"))
        self.evaluate()
        self.assertEqual(len(self.api.writes), 1)

    def test_empty_gate_refuses_approval(self):
        self.api.protection["enabled"] = False
        self.evaluate()
        self.assertEqual(self.api.writes, [])

    def test_missing_classic_app_bindings_block_even_when_ruleset_has_the_context(self):
        self.api.protection["required_status_checks"]["checks"] = []
        self.api.rules = [{"type": "required_status_checks", "parameters": {
            "required_status_checks": [{"context": "build"}]}}]
        self.evaluate()
        self.assertEqual(self.api.writes, [])

    def test_ruleset_gates_when_classic_status_checks_are_disabled(self):
        for classic in ({"enforcement_level": "off", "contexts": [], "checks": []}, None):
            with self.subTest(classic=classic):
                self.api = FakeGitHub()
                self.api.protection["required_status_checks"] = classic
                self.api.rules = [{"type": "required_status_checks", "parameters": {
                    "required_status_checks": [{"context": "lint", "integration_id": 15368}]}}]
                self.evaluate()
                self.assertEqual(self.api.writes, [])
                self.api.runs = [check("lint"), bot_pass()]
                self.evaluate()
                self.assertEqual(len(self.api.writes), 1)

    def test_api_failures_propagate_without_approval(self):
        for endpoint in ("/branches/", "/rules/", "/check-runs?", "/statuses?", "/reviews?"):
            with self.subTest(endpoint=endpoint):
                self.api.fail_path = endpoint
                with self.assertRaises(RuntimeError):
                    self.evaluate()
                self.assertEqual(self.api.writes, [])

    def test_required_commit_status_cannot_be_hidden_by_check_success(self):
        self.api.statuses = [{"context": "build", "id": 1, "state": "failure"}]
        self.evaluate()
        self.assertEqual(self.api.writes, [])

    def test_unpinned_legacy_status_can_satisfy_requirement(self):
        self.api.protection["required_status_checks"]["checks"][0]["app_id"] = None
        self.api.runs = [bot_pass()]
        self.api.statuses = [{"context": "build", "id": 1, "state": "pending"}]
        self.evaluate()
        self.assertEqual(self.api.writes, [])
        self.api.statuses.append({"context": "build", "id": 2, "state": "success"})
        self.evaluate()
        self.assertEqual(len(self.api.writes), 1)

    def test_dismissed_approval_does_not_deduplicate(self):
        self.api.reviews = [{"id": 1, "state": "DISMISSED", "commit_id": SHA,
                             "user": {"login": "approver"}}]
        self.evaluate()
        self.assertEqual(len(self.api.writes), 1)

    def test_self_approval_is_rejected(self):
        self.api.login = "loft-bot"
        self.evaluate()
        self.assertEqual(self.api.writes, [])

    def test_old_commit_approval_does_not_deduplicate(self):
        self.api.reviews = [{"id": 1, "state": "APPROVED", "commit_id": "b" * 40,
                             "user": {"login": "approver"}}]
        self.evaluate()
        self.assertEqual(len(self.api.writes), 1)

    def test_required_workflow_rule_refuses_unverified_gate(self):
        self.api.rules = [{"type": "workflows"}]
        self.evaluate()
        self.assertEqual(self.api.writes, [])

    def test_test_merge_failure_blocks_green_head(self):
        self.api.pr["merge_commit_sha"] = "d" * 40
        original = self.api.items

        def items(path, key=None):
            if "d" * 40 in path and "check-runs" in path:
                return [check(conclusion="failure")]
            return original(path, key)

        self.api.items = items
        self.evaluate()
        self.assertEqual(self.api.writes, [])

    def evaluate_with_e2e(self):
        completion.evaluate(self.api, self.api, REPO, self.event, {"loft-bot"}, set(), E2E_GATE)

    def test_extra_check_must_run_and_pass_on_the_head(self):
        cases = [("missing", [], 0),
                 ("pending", [check(E2E, status="in_progress", conclusion=None, id=2)], 0),
                 ("failed", [check(E2E, "failure", id=2)], 0),
                 ("skipped after a failed dependency", [check(E2E, "skipped", id=2)], 0),
                 ("cancelled", [check(E2E, "cancelled", id=2)], 0),
                 ("neutral", [check(E2E, "neutral", id=2)], 0),
                 ("another app", [check(E2E, app=99, id=2)], 0),
                 ("passed", [check(E2E, id=2)], 1)]
        for name, e2e_runs, approvals in cases:
            with self.subTest(name):
                self.api = FakeGitHub()
                self.api.runs = [check(), bot_pass()] + e2e_runs
                self.evaluate_with_e2e()
                self.assertEqual(len(self.api.writes), approvals)

    def test_commit_status_cannot_stand_in_for_extra_check(self):
        self.api.statuses = [{"context": E2E, "id": 1, "state": "success"}]
        self.evaluate_with_e2e()
        self.assertEqual(self.api.writes, [])

    def test_extra_check_skip_cannot_hide_failure_but_successful_rerun_can(self):
        self.api.runs += [check(E2E, "failure", id=2), check(E2E, "skipped", id=3)]
        self.evaluate_with_e2e()
        self.assertEqual(self.api.writes, [])
        self.api.runs.append(check(E2E, id=4))
        self.evaluate_with_e2e()
        self.assertEqual(len(self.api.writes), 1)

    def test_extra_check_pending_rerun_cannot_reuse_previous_success(self):
        self.api.runs += [check(E2E, id=2), check(E2E, status="queued", conclusion=None, id=3)]
        self.evaluate_with_e2e()
        self.assertEqual(self.api.writes, [])

    def test_required_checks_still_gate_alongside_extra_checks(self):
        self.api.runs = [check(conclusion="failure"), check(E2E, id=2), bot_pass()]
        self.evaluate_with_e2e()
        self.assertEqual(self.api.writes, [])

    def test_reconcile_applies_extra_checks(self):
        completion.reconcile(self.api, self.api, REPO, {"loft-bot"}, set(), E2E_GATE)
        self.assertEqual(self.api.writes, [])
        self.api.runs.append(check(E2E, id=2))
        completion.reconcile(self.api, self.api, REPO, {"loft-bot"}, set(), E2E_GATE)
        self.assertEqual(len(self.api.writes), 1)

    def test_extra_check_gates_the_head_not_the_test_merge(self):
        self.api.pr["merge_commit_sha"] = "d" * 40
        self.api.runs.append(check(E2E, id=2))
        original = self.api.items

        def items(path, key=None):
            if "d" * 40 in path and "check-runs" in path:
                return [check()]
            return original(path, key)

        self.api.items = items
        self.evaluate_with_e2e()
        self.assertEqual(len(self.api.writes), 1)

    def test_approval_names_the_extra_checks(self):
        self.api.runs.append(check(E2E, id=2))
        self.evaluate_with_e2e()
        self.assertIn(E2E, self.api.writes[0]["body"])

    def test_extra_check_counts_only_the_pull_request_suite(self):
        # A /test-e2e command dispatches the same workflow on the head. Its job has
        # the same name, runs a filtered suite and can succeed with failed tests, so
        # it must neither satisfy the gate nor outrank the pull_request run.
        cases = [("dispatch success, no pull_request run", [check(E2E, id=2, run=2)], 0),
                 ("later dispatch success hides pull_request failure",
                  [check(E2E, "failure", id=2), check(E2E, id=3, run=2)], 0),
                 ("pending dispatch does not hold a passed pull_request run",
                  [check(E2E, id=2), check(E2E, status="queued", conclusion=None, id=3, run=2)], 1),
                 ("pull_request success", [check(E2E, id=2), check(E2E, "failure", id=3, run=2)], 1)]
        for name, e2e_runs, approvals in cases:
            with self.subTest(name):
                self.api = FakeGitHub()
                self.api.runs = [check(), bot_pass()] + e2e_runs
                self.evaluate_with_e2e()
                self.assertEqual(len(self.api.writes), approvals)

    def test_extra_check_needs_an_actions_job_url_in_this_repo_for_this_head(self):
        def detached(url):
            return {**check(E2E, id=2), "details_url": url}
        cases = [("no job url", detached(None)),
                 ("another repository", detached("https://github.com/fork/example/actions/runs/1/job/2")),
                 ("not an actions job", detached("https://ci.example.com/runs/1/job/2")),
                 ("url with a suffix", detached(f"https://github.com/{REPO}/actions/runs/1/job/2/x"))]
        for name, e2e in cases:
            with self.subTest(name):
                self.api = FakeGitHub()
                self.api.runs = [check(), e2e, bot_pass()]
                self.evaluate_with_e2e()
                self.assertEqual(self.api.writes, [])
        self.api = FakeGitHub()
        self.api.workflow_runs["1"]["head_sha"] = "c" * 40
        self.api.runs = [check(), check(E2E, id=2), bot_pass()]
        self.evaluate_with_e2e()
        self.assertEqual(self.api.writes, [])

    def test_workflow_run_read_failure_blocks_approval(self):
        self.api.runs.append(check(E2E, id=2))
        self.api.fail_path = "/actions/runs/"
        with self.assertRaises(RuntimeError):
            self.evaluate_with_e2e()
        self.assertEqual(self.api.writes, [])

    def test_runs_are_read_only_when_extra_checks_are_set_and_once_per_gate(self):
        self.api.runs += [check(E2E, "failure", id=2), check(E2E, id=3)]
        self.evaluate()
        self.assertEqual(self.api.run_reads, [])
        self.api = FakeGitHub()
        self.api.runs += [check(E2E, "failure", id=2), check(E2E, id=3)]
        self.evaluate_with_e2e()
        self.assertEqual(len(self.api.writes), 1)
        # Gated twice (before and after the approval re-read), one run read each time.
        self.assertEqual(self.api.run_reads, ["1", "1"])
        self.assertEqual(self.api.job_reads, ["2", "3", "2", "3"])

    def test_extra_check_must_be_the_linked_jobs_own_check_run(self):
        # details_url is publisher-supplied. A custom check named E2E Tests, posted
        # with GITHUB_TOKEN (same Actions app id) and linking a real pull_request job,
        # must not count: the job record names its own check run, and that is not it.
        forged = {**check(E2E, id=9), "details_url": f"https://github.com/{REPO}/actions/runs/1/job/7"}
        # The baseline job record names the candidate (check run 9) as its own; each
        # case breaks one binding.
        job = {"id": 7, "run_id": 1, "head_sha": SHA,
               "check_run_url": f"https://api.github.com/repos/{REPO}/check-runs/9"}
        cases = [("job names this check run", {}, 1),
                 ("job names another check run",
                  {"check_run_url": f"https://api.github.com/repos/{REPO}/check-runs/7"}, 0),
                 ("job in another run than the url", {"run_id": 2}, 0),
                 ("job on another head", {"head_sha": "c" * 40}, 0),
                 ("job check run in another repository",
                  {"check_run_url": "https://api.github.com/repos/fork/example/check-runs/9"}, 0),
                 ("job without a check run url", {"check_run_url": None}, 0)]
        for name, change, approvals in cases:
            with self.subTest(name):
                self.api = FakeGitHub()
                self.api.jobs = {"7": {**job, **change}}
                self.api.runs = [check(), forged, bot_pass()]
                self.evaluate_with_e2e()
                self.assertEqual(len(self.api.writes), approvals)

    def test_forged_success_cannot_hide_the_jobs_own_failure(self):
        forged = {**check(E2E, id=9), "details_url": f"https://github.com/{REPO}/actions/runs/1/job/2"}
        self.api.runs = [check(), check(E2E, "failure", id=2), forged, bot_pass()]
        self.evaluate_with_e2e()
        self.assertEqual(self.api.writes, [])

    def test_workflow_job_read_failure_blocks_approval(self):
        self.api.runs.append(check(E2E, id=2))
        self.api.fail_path = "/actions/jobs/"
        with self.assertRaises(RuntimeError):
            self.evaluate_with_e2e()
        self.assertEqual(self.api.writes, [])

    def retarget(self, at="2026-11-17T10:30:00Z", event="base_ref_changed"):
        self.api.events = [{"event": "labeled", "created_at": "2026-11-17T09:00:00Z"},
                           {"event": event, "created_at": at},
                           {"event": "head_ref_force_pushed", "created_at": "2026-11-17T09:40:00Z"}]

    def test_e2e_pass_from_the_old_target_leaves_a_retargeted_pr_unapproved(self):
        # A retarget keeps the head SHA, so the pull_request E2E pass on it tested the
        # old base. The suite vcluster-pro's e2e-retarget.yaml dispatches for the new
        # base is a workflow_dispatch run, which never counts, so a person approves.
        cases = [("pass from the old target", [check(E2E, id=2)], {}),
                 ("plus a passing retarget dispatch", [check(E2E, id=2), check(E2E, id=3, run=2)],
                  {"2": "2026-11-17T10:31:00Z"}),
                 ("retarget after the old base was deleted", [check(E2E, id=2)],
                  {"event": "automatic_base_change_succeeded"}),
                 ("retarget in the same second the run was created", [check(E2E, id=2)],
                  {"at": "2026-11-17T09:50:00Z"}),
                 ("retarget while the run was in progress", [check(E2E, id=2)],
                  {"at": "2026-11-17T09:51:00+00:00"}),
                 ("plus a passing pull_request run after the retarget",
                  [check(E2E, id=2), check(E2E, id=4, run=3)], {"3": "2026-11-17T10:45:00Z"})]
        for name, e2e_runs, change in cases:
            with self.subTest(name):
                self.api = FakeGitHub()
                self.retarget(change.get("at", "2026-11-17T10:30:00Z"), change.get("event", "base_ref_changed"))
                if "2" in change:
                    self.api.workflow_runs["2"]["created_at"] = change["2"]
                if "3" in change:
                    self.api.workflow_runs["3"] = {"event": "pull_request", "head_sha": SHA,
                                                   "created_at": change["3"]}
                self.api.runs = [check(), bot_pass()] + e2e_runs
                self.evaluate_with_e2e()
                self.assertEqual(self.api.writes, [])
                completion.reconcile(self.api, self.api, REPO, {"loft-bot"}, set(), E2E_GATE)
                self.assertEqual(self.api.writes, [])

    def test_any_retarget_leaves_the_pr_unapproved(self):
        # Run 1 was created after the retarget, but its creation time does not show
        # which PR or base it tested, so an earlier retarget still holds approval.
        cases = [("one retarget before the run", ["2026-11-17T09:40:00Z"]),
                 ("two retargets before the run", ["2026-11-17T09:30:00Z", "2026-11-17T09:40:00Z"]),
                 ("retargets before and after the run", ["2026-11-17T09:40:00Z", "2026-11-17T10:30:00Z"])]
        for name, times in cases:
            with self.subTest(name):
                self.api = FakeGitHub()
                self.api.events = [{"event": "base_ref_changed", "created_at": at} for at in times]
                self.api.runs.append(check(E2E, id=2))
                self.evaluate_with_e2e()
                self.assertEqual(self.api.writes, [])
        self.api = FakeGitHub()
        self.api.runs.append(check(E2E, id=2))
        self.evaluate_with_e2e()
        self.assertEqual(len(self.api.writes), 1)

    def test_pull_request_e2e_after_a_retarget_does_not_count(self):
        # A pull_request run created after the last retarget (a reopen, say) shares
        # the head SHA with every PR on that commit, so nothing ties it to this PR's
        # current base. A person approves, and no job or run is read to decide it.
        self.retarget()
        self.api.workflow_runs["3"] = {"event": "pull_request", "head_sha": SHA,
                                       "created_at": "2026-11-17T10:45:00Z"}
        self.api.runs = [check(), check(E2E, "failure", id=2), check(E2E, id=4, run=3), bot_pass()]
        self.evaluate_with_e2e()
        self.assertEqual(self.api.writes, [])
        completion.reconcile(self.api, self.api, REPO, {"loft-bot"}, set(), E2E_GATE)
        self.assertEqual(self.api.writes, [])
        self.assertEqual(self.api.job_reads, [])
        self.assertEqual(self.api.run_reads, [])

    def test_other_pr_events_do_not_hold_approval(self):
        self.api.events = [{"event": "labeled", "created_at": "2026-11-17T11:00:00Z"},
                           {"event": "head_ref_force_pushed", "created_at": "2026-11-17T11:00:00Z"},
                           {"event": "automatic_base_change_failed", "created_at": "2026-11-17T11:00:00Z"}]
        self.api.runs.append(check(E2E, id=2))
        self.evaluate_with_e2e()
        self.assertEqual(len(self.api.writes), 1)

    def test_pr_event_read_failure_blocks_approval(self):
        self.api.runs.append(check(E2E, id=2))
        self.api.fail_path = "/events?"
        with self.assertRaises(RuntimeError):
            self.evaluate_with_e2e()
        self.assertEqual(self.api.writes, [])

    def test_pr_events_are_read_only_with_extra_checks(self):
        self.retarget()
        self.evaluate()
        self.assertEqual(len(self.api.writes), 1)
        self.assertEqual(self.api.event_reads, 0)

    def test_pr_event_error_names_the_operation(self):
        error = subprocess.CalledProcessError(1, ["gh"], stderr="body (HTTP 403)")
        with patch.object(completion.subprocess, "run", side_effect=error):
            with self.assertRaises(completion.ApiFailure) as caught:
                completion.GitHub("secret").api(f"repos/{REPO}/issues/123/events?per_page=100", paginate=True)
        self.assertEqual(str(caught.exception), "gh api: read pull request events: HTTP 403")

    def unprotected(self):
        self.api.protection = {"enabled": False}

    def test_branch_without_required_checks_gates_every_check_and_e2e(self):
        # v0.35 and v0.36 require no status checks. With extra checks named, every
        # check and status on the head must end green, plus the extra checks.
        cases = [("all green", [check(), check(E2E, id=2)], [], 1),
                 ("e2e missing", [check()], [], 0),
                 ("e2e failed", [check(), check(E2E, "failure", id=2)], [], 0),
                 ("e2e only from a dispatch", [check(), check(E2E, id=2, run=2)], [], 0),
                 ("another check failed", [check("lint", "failure"), check(E2E, id=2)], [], 0),
                 ("another check pending",
                  [check("lint", status="in_progress", conclusion=None), check(E2E, id=2)], [], 0),
                 ("another check cancelled", [check("lint", "cancelled"), check(E2E, id=2)], [], 0),
                 ("another app failed", [check("lint", "failure", app=99), check(E2E, id=2)], [], 0),
                 ("skipped and neutral checks", [check("lint", "skipped"), check("docs", "neutral", id=3),
                                                 check(E2E, id=2)], [], 1),
                 ("skipped rerun hides no failure",
                  [check("lint", "failure"), check("lint", "skipped", id=3), check(E2E, id=2)], [], 0),
                 ("successful rerun replaces a failure",
                  [check("lint", "failure"), check("lint", id=3), check(E2E, id=2)], [], 1),
                 ("pending rerun after success",
                  [check("lint"), check("lint", status="queued", conclusion=None, id=3), check(E2E, id=2)], [], 0),
                 ("failed dispatch of e2e does not block",
                  [check(), check(E2E, id=2), check(E2E, "failure", id=3, run=2)], [], 1),
                 ("failed status", [check(), check(E2E, id=2)], [{"context": "ext", "id": 1, "state": "failure"}], 0),
                 ("pending status", [check(), check(E2E, id=2)], [{"context": "ext", "id": 1, "state": "pending"}], 0),
                 ("status passed on retry", [check(), check(E2E, id=2)],
                  [{"context": "ext", "id": 1, "state": "failure"}, {"context": "ext", "id": 2, "state": "success"}], 1)]
        for name, runs, statuses, approvals in cases:
            with self.subTest(name):
                self.api = FakeGitHub()
                self.unprotected()
                self.api.runs, self.api.statuses = runs + [bot_pass()], statuses
                self.evaluate_with_e2e()
                self.assertEqual(len(self.api.writes), approvals)

    def test_branch_without_required_checks_leaves_a_retargeted_pr_unapproved(self):
        self.unprotected()
        self.retarget()
        self.api.runs = [check(), check(E2E, id=2), bot_pass()]
        self.evaluate_with_e2e()
        self.assertEqual(self.api.writes, [])

    def test_branch_without_required_checks_is_refused_without_extra_checks(self):
        self.unprotected()
        self.api.runs = [check(), check(E2E, id=2), bot_pass()]
        self.evaluate()
        self.assertEqual(self.api.writes, [])

    def test_branch_without_required_checks_reconciles_and_gates_the_test_merge(self):
        self.unprotected()
        self.api.runs = [check(), check(E2E, id=2), bot_pass()]
        self.api.pr["merge_commit_sha"] = "d" * 40
        original = self.api.items

        def items(path, key=None):
            if "d" * 40 in path and "check-runs" in path:
                return [check("lint", "failure", id=5)]
            return original(path, key)

        self.api.items = items
        completion.reconcile(self.api, self.api, REPO, {"loft-bot"}, set(), E2E_GATE)
        self.assertEqual(self.api.writes, [])
        self.api.items = original
        completion.reconcile(self.api, self.api, REPO, {"loft-bot"}, set(), E2E_GATE)
        self.assertEqual(len(self.api.writes), 1)

    def test_required_workflow_rule_still_refuses_with_extra_checks(self):
        self.unprotected()
        self.api.rules = [{"type": "workflows"}]
        self.api.runs = [check(), check(E2E, id=2), bot_pass()]
        self.evaluate_with_e2e()
        self.assertEqual(self.api.writes, [])


class TransportTests(unittest.TestCase):
    @patch.object(completion.subprocess, "run")
    def test_all_pages_are_consumed_with_read_identity(self, run):
        run.return_value.stdout = json.dumps([{"check_runs": [{"id": 1}]},
                                             {"check_runs": [{"id": 2}]}])
        api = completion.GitHub("read-token")
        self.assertEqual(api.items("repos/o/r/commits/sha/check-runs", "check_runs"),
                         [{"id": 1}, {"id": 2}])
        args, kwargs = run.call_args
        self.assertIn("--paginate", args[0])
        self.assertIn("--slurp", args[0])
        self.assertEqual(kwargs["env"]["GH_TOKEN"], "read-token")

    @patch.object(completion.subprocess, "run")
    def test_required_checks_use_rest_with_read_identity_and_quoted_branch(self, run):
        run.side_effect = [
            subprocess.CompletedProcess([], 0, stdout=json.dumps({"protection": FakeGitHub().protection})),
            subprocess.CompletedProcess([], 0, stdout="[[]]"),
        ]
        checks = completion.required_checks(completion.GitHub("read-token"), REPO, "release/5.0")
        self.assertEqual(checks, {("build", 15368)})
        self.assertEqual([call.args[0] for call in run.call_args_list], [
            ["gh", "api", f"repos/{REPO}/branches/release%2F5.0"],
            ["gh", "api", f"repos/{REPO}/rules/branches/release%2F5.0?per_page=100", "--paginate", "--slurp"],
        ])
        for call in run.call_args_list:
            self.assertEqual(call.kwargs["env"]["GH_TOKEN"], "read-token")
            self.assertIsNone(call.kwargs["input"])

    def test_extra_required_checks_parse_comma_separated_names(self):
        self.assertEqual(completion.extra_required_checks(" E2E Tests, ,Lint ,"),
                         frozenset({"E2E Tests", "Lint"}))
        self.assertEqual(completion.extra_required_checks(""), frozenset())

    def test_main_passes_extra_required_checks(self):
        base = {"GITHUB_EVENT_NAME": "schedule", "GITHUB_REPOSITORY": "o/r",
                "CI_READ_TOKEN": "x", "APPROVER_TOKEN": "x", "TRUSTED_AUTHORS": "bot"}
        for extra, expected in (({"EXTRA_REQUIRED_CHECKS": " E2E Tests, ,"}, frozenset({"E2E Tests"})),
                                ({}, frozenset())):
            with self.subTest(extra=extra), patch.dict(os.environ, {**base, **extra}, clear=True), \
                    patch.object(completion, "reconcile") as reconcile:
                self.assertEqual(completion.main(), 0)
                self.assertEqual(reconcile.call_args.args[-1], expected)

    @patch.dict(os.environ, {"GITHUB_EVENT_NAME": "workflow_run"}, clear=True)
    def test_missing_configuration_fails_with_annotation(self):
        with patch("builtins.print") as printer:
            self.assertEqual(completion.main(), 1)
        self.assertIn("::warning::Completion approval failed", printer.call_args.args[0])

    @patch.dict(os.environ, {"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_REPOSITORY": "o/r",
                            "GITHUB_EVENT_PATH": "/event", "CI_READ_TOKEN": "x",
                            "APPROVER_TOKEN": "x", "TRUSTED_AUTHORS": "bot"}, clear=True)
    def test_api_error_logs_safe_operation_and_http_status(self):
        error = subprocess.CalledProcessError(1, ["gh", "secret"], stderr="secret (HTTP 403)\nmore secret")
        with patch.object(completion.subprocess, "run", side_effect=error):
            with self.assertRaises(completion.ApiFailure) as caught:
                completion.GitHub("secret").api("repos/o/r/pulls/123/reviews", {})
        self.assertEqual(str(caught.exception), "gh api: submit review: HTTP 403")

    def test_workflow_run_error_names_the_operation(self):
        error = subprocess.CalledProcessError(1, ["gh"], stderr="body (HTTP 403)")
        with patch.object(completion.subprocess, "run", side_effect=error):
            with self.assertRaises(completion.ApiFailure) as caught:
                completion.GitHub("secret").api(f"repos/{REPO}/actions/runs/1")
        self.assertEqual(str(caught.exception), "gh api: read workflow run: HTTP 403")

    def test_workflow_job_error_names_the_operation(self):
        error = subprocess.CalledProcessError(1, ["gh"], stderr="body (HTTP 403)")
        with patch.object(completion.subprocess, "run", side_effect=error):
            with self.assertRaises(completion.ApiFailure) as caught:
                completion.GitHub("secret").api(f"repos/{REPO}/actions/jobs/1")
        self.assertEqual(str(caught.exception), "gh api: read workflow job: HTTP 403")

    def test_api_error_without_http_reports_exit_code(self):
        error = subprocess.CalledProcessError(4, "gh", stderr="secret")
        with patch.object(completion.subprocess, "run", side_effect=error):
            with self.assertRaises(completion.ApiFailure) as caught:
                completion.GitHub("secret").api(f"repos/{REPO}/branches/release-5.0")
        self.assertEqual(str(caught.exception), "gh api: read branch protection: exit code 4")

    @patch.dict(os.environ, {"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_REPOSITORY": "o/r",
                            "GITHUB_EVENT_PATH": "/event", "CI_READ_TOKEN": "x",
                            "APPROVER_TOKEN": "x", "TRUSTED_AUTHORS": "bot"}, clear=True)
    def test_api_error_fails_main_without_leaking_body(self):
        error = completion.ApiFailure("gh api: read check runs: HTTP 403")
        with patch.object(completion.Path, "read_text", return_value="{}"), \
             patch.object(completion, "evaluate", side_effect=error), \
             patch("builtins.print") as printer:
            self.assertEqual(completion.main(), 1)
        self.assertIn("gh api: read check runs: HTTP 403", printer.call_args.args[0])


if __name__ == "__main__":
    unittest.main()
