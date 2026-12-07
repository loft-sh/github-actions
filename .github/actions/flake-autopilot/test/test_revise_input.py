import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import revise_input

REPO = "loft-sh/loft-enterprise"  # noqa: E402
import verify_fix  # noqa: E402
from revise_input import BUILD_FAILED, MAX_EXCERPT_CHARS, MESSAGE_LIMIT, PROMPT_TEMPLATE, build, ginkgo_job, informative  # noqa: E402

VERIFY = {"repo": "loft-sh/loft-enterprise", "pr": 42, "url": "https://github.com/loft-sh/loft-enterprise/pull/42",
          "branch": "flake-fixer/99-feature-deletion", "head_sha": "abc123", "base_sha": "base000", "author": "vcluster-qa-bot[bot]", "round": 1,
          "filter": "feature: containsAny deletion", "verdict": "failed", "lint": [],
          "runs": [{"n": 1, "id": 101, "url": "https://x/runs/101", "status": "completed", "conclusion": "success", "passed": 5, "failed": {}, "suite_failures": [], "note": ""},
                   {"n": 2, "id": 102, "url": "https://x/runs/102", "status": "completed", "conclusion": "failure", "passed": 4,
                    "failed": {"Deletion blocks": "timed out after 30s, password=hunter2"}, "suite_failures": ["BeforeSuite: token=abcdefghij1234567890ABCDEF"], "note": ""},
                   {"n": 3, "id": 103, "url": "https://x/runs/103", "status": "completed", "conclusion": "failure", "passed": 0, "failed": {}, "suite_failures": [], "note": BUILD_FAILED}],
          "checks": [],
          "check_failures": [{"name": "e2e-platform (1)", "url": "https://x/runs/8/job/1", "run_id": 8, "job_id": 1,
                              "failed": {"Deletion blocks": "again", "Deletion allows": "boom"}, "suite_failures": [], "annotations": []},
                             {"name": "Flake lint", "url": "https://x/runs/9/job/1", "run_id": 9, "job_id": 1, "failed": {}, "suite_failures": [],
                              "annotations": ["flake-lint: e2e/x.go: a fixed delay added"]},
                             {"name": "unit-tests", "url": "https://x/runs/10/job/77", "run_id": 10, "job_id": 77, "failed": {}, "suite_failures": [], "annotations": ["Process completed with exit code 1."]}]}
LOG = ["• [FAILED] [1.000 seconds]", "Deletion [It] blocks [pr]", "  STEP: ADMIN_PASSWORD=Example123!", "  expected 200, got 409",
       "------------------------------", "• [FAILED] [1.000 seconds]", "Deletion [It] allows [pr]", "  the other one", "------------------------------"]
BUILD_LOG = ["go: downloading", "# loft-enterprise/e2e", "e2e/test_deletion.go:12:2: undefined: foo", "FAIL password=hunter2", "exit status 2"]


class PromptTest(unittest.TestCase):
    def test_the_prompt_names_the_repository(self):
        self.assertIn("loft-enterprise", revise_input.prompt("loft-sh/loft-enterprise"))
        self.assertIn("vcluster-pro ", revise_input.prompt("loft-sh/vcluster-pro"))
        self.assertNotIn("loft-enterprise", revise_input.prompt("loft-sh/vcluster-pro"))


class BuildTest(unittest.TestCase):
    def test_the_revision_carries_the_test_roots_the_fix_was_given(self):
        def log_lines_of(repo, run_id):
            return BUILD_LOG if run_id == 103 else LOG

        def job_lines_of(repo, job_id):
            return []
        self.assertEqual(build(VERIFY, ["e2e/test_deletion.go"], log_lines_of, job_lines_of)["test_roots"], ["e2e/"])
        with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_TEST_ROOTS": "e2e/,staging/github.com/loft-sh/vcluster/e2e/"}):
            self.assertEqual(build(VERIFY, ["e2e/test_deletion.go"], log_lines_of, job_lines_of)["test_roots"], ["e2e/", "staging/github.com/loft-sh/vcluster/e2e/"],
                             "Piotr on github-actions#434: the fixer keeps its files under the same roots in a revision")

    def test_each_failed_spec_gets_one_excerpt_for_the_round_and_a_repeat_points_at_it(self):
        fetched_runs, fetched_jobs = [], []

        def log_lines_of(repo, run_id):
            fetched_runs.append(run_id)
            return BUILD_LOG if run_id == 103 else LOG

        def job_lines_of(repo, job_id):
            fetched_jobs.append(job_id)
            return ["unit", "--- FAIL: TestX", "password=hunter2"]
        data = build(VERIFY, ["e2e/test_deletion.go"], log_lines_of, job_lines_of)
        self.assertEqual(data["mode"], "revise")
        self.assertEqual(data["pr"], {"number": 42, "url": VERIFY["url"], "branch": VERIFY["branch"], "head_sha": "abc123", "base_sha": "base000",
                                      "author": "vcluster-qa-bot[bot]", "files": ["e2e/test_deletion.go"]})
        self.assertEqual((data["round"], data["filter"], data["verification"]["verdict"], data["verification"]["lint"]), (1, "feature: containsAny deletion", "failed", []))
        self.assertEqual(fetched_runs, [102, 103, 8], "one log per run that failed something, in order")
        self.assertEqual(fetched_jobs, [77], "a red check whose only annotation is GitHub's exit code gets its own job's tail")
        run2 = data["verification"]["runs"][1]
        blocks = run2["failed"]["Deletion blocks"]
        self.assertEqual(blocks["failure_message"], "timed out after 30s, password=[redacted]")
        self.assertIn("Deletion [It] blocks [pr]", blocks["job_log_excerpt"])
        self.assertIn("ADMIN_PASSWORD=[redacted]", blocks["job_log_excerpt"])
        self.assertNotIn("the other one", blocks["job_log_excerpt"])
        self.assertEqual(run2["suite_failures"], ["BeforeSuite: token=[redacted]"])
        run3 = data["verification"]["runs"][2]
        self.assertEqual((run3["note"], run3["failed"]), (BUILD_FAILED, {}))
        self.assertIn("e2e/test_deletion.go:12:2: undefined: foo", run3["log_tail"])
        self.assertIn("FAIL password=[redacted]", run3["log_tail"])
        e2e, lint, unit = data["verification"]["pr_checks_failed"]
        self.assertEqual(e2e["failed"]["Deletion blocks"], {"failure_message": "again", "job_log_excerpt": "", "same_as": "run 2"})
        self.assertIn("the other one", e2e["failed"]["Deletion allows"]["job_log_excerpt"])
        self.assertEqual((lint["annotations"], "log_tail" in lint), (["flake-lint: e2e/x.go: a fixed delay added"], False))
        self.assertIn("--- FAIL: TestX\npassword=[redacted]", unit["log_tail"])
        self.assertEqual(unit["annotations"], ["Process completed with exit code 1."], "the annotation itself still travels")

    def test_a_long_failure_message_is_cut_like_the_nightly_input(self):
        verify = json.loads(json.dumps(VERIFY))
        verify["runs"][1]["failed"] = {"Deletion blocks": "x" * (MESSAGE_LIMIT + 50)}
        verify["check_failures"] = []
        data = build(verify, [], lambda repo, run_id: [], lambda repo, job_id: [])
        message = data["verification"]["runs"][1]["failed"]["Deletion blocks"]["failure_message"]
        self.assertEqual(len(message), MESSAGE_LIMIT + len("\n[truncated]"))
        self.assertTrue(message.endswith("\n[truncated]"))

    def test_a_spec_whose_first_log_could_not_be_read_gets_its_own_excerpt_later(self):
        data = build(VERIFY, [], lambda repo, run_id: [] if run_id == 102 else LOG, lambda repo, job_id: [])
        run2 = data["verification"]["runs"][1]["failed"]["Deletion blocks"]
        self.assertEqual((run2["job_log_excerpt"], "same_as" in run2), ("", False))
        e2e = data["verification"]["pr_checks_failed"][0]["failed"]["Deletion blocks"]
        self.assertIn("Deletion [It] blocks [pr]", e2e["job_log_excerpt"])
        self.assertNotIn("same_as", e2e, "an empty excerpt is not one to point back at")

    def test_a_second_attempt_carries_its_first_attempt_the_skip_reason_and_lost_twice(self):
        again = dict(VERIFY["runs"][1], id=202, url="https://x/runs/202", failed={"Deletion deploys": "OutOfSync"}, suite_failures=[],
                     targets={"Deletion blocks": "skipped"}, lost_twice=True,
                     skipped_because={"Deletion blocks": "Spec skipped because a BeforeAll node failed, token=abcdefghij1234567890ABCDEF"})
        verify = {**VERIFY, "runs": [again], "runs_rerun": [{"n": 2, "id": 102, "url": "https://x/runs/102", "failed": ["Deletion deploys"], "lost": True, "lost_twice": True}]}
        (r,) = build(verify, [], log_lines_of=lambda repo, run_id: [], job_lines_of=lambda repo, job_id: [])["verification"]["runs"]
        self.assertEqual(r["first_attempt"], {"id": 102, "url": "https://x/runs/102", "failed": ["Deletion deploys"]}, "the fixer sees both attempts")
        self.assertTrue(r["lost_twice"])
        apart = dict(again, lost_twice=False, lost_apart={"first": {"id": 102, "url": "https://x/runs/102", "skipped": ["Deletion keeps"], "failed": ["Deletion deploys"]}, "skipped": ["Deletion blocks"]},
                     never_ran=None)
        verify_apart = {**verify, "runs": [apart], "runs_rerun": [{**verify["runs_rerun"][0], "targets": {"Deletion blocks": "passed", "Deletion keeps": "skipped"}}]}
        (r2,) = build(verify_apart, [], log_lines_of=lambda repo, run_id: [], job_lines_of=lambda repo, job_id: [])["verification"]["runs"]
        self.assertEqual((r2["lost_apart"]["skipped"], r2["first_attempt"]["targets"]), (["Deletion blocks"], {"Deletion blocks": "passed", "Deletion keeps": "skipped"}),
                         "each attempt's target results reach the fixer")
        self.assertNotIn("lost_twice", r2)
        stands = dict(VERIFY["runs"][1], failed={"Fleet Grafana bounds": "403"}, suite_failures=[], targets={"Deletion blocks": "passed"})
        verify_stands = {**VERIFY, "runs": [stands], "runs_rerun": [{"n": 2, "id": 102, "url": "https://x/runs/102", "failed": ["Fleet Grafana bounds"],
                                                                     "lost_retry": {"id": 202, "url": "https://x/runs/202", "failed": ["Deletion deploys"]}}]}
        (r3,) = build(verify_stands, [], log_lines_of=lambda repo, run_id: [], job_lines_of=lambda repo, job_id: [])["verification"]["runs"]
        self.assertEqual(r3["second_attempt"], {"id": 202, "url": "https://x/runs/202", "failed": ["Deletion deploys"]}, "the first attempt stands, and the fixer still sees the re-run that lost its setup")
        self.assertNotIn("first_attempt", r3)
        self.assertIn("`second_attempt`", PROMPT_TEMPLATE)
        self.assertEqual(r["skipped_because"], {"Deletion blocks": "Spec skipped because a BeforeAll node failed, token=[redacted]"})
        plain = build(VERIFY, [], log_lines_of=lambda repo, run_id: [], job_lines_of=lambda repo, job_id: [])["verification"]["runs"][1]
        for key in ("first_attempt", "lost_twice", "skipped_because"):
            self.assertNotIn(key, plain, "a run of one attempt carries none of it")
        for text in ("`first_attempt`", "`skipped_because`", "`lost_twice`", "`lost_apart`"):
            self.assertIn(text, PROMPT_TEMPLATE)

    def test_the_lookup_travels_keyed_by_the_prs_specs_or_says_it_did_not_run(self):
        verify = {"repo": REPO, "pr": 42, "url": "u", "branch": "flake-fixer/x", "head_sha": "h", "verdict": "failed", "round": 1, "filter": "feature: containsAny deletion",
                  "runs": [{"n": 1, "id": 101, "url": "", "status": "completed", "conclusion": "failure", "passed": 1, "failed": {}, "targets": {"Deletion blocks": "failed"}}],
                  "check_failures": []}
        known = {"specs": {"Deletion blocks": {"issues": [{"id": "ENGAPPS-1214"}], "prs": [], "flags": {"product_bug_open": True}, "errors": []}}}
        data = revise_input.build(verify, [], log_lines_of=lambda repo, run_id: [], job_lines_of=lambda repo, job_id: [], known=known)
        self.assertEqual(data["known"], {"Deletion blocks": {"issues": [{"id": "ENGAPPS-1214"}], "prs": [], "flags": {"product_bug_open": True}, "note": ""}})
        bare = revise_input.build(verify, [], log_lines_of=lambda repo, run_id: [], job_lines_of=lambda repo, job_id: [])
        self.assertEqual(bare["known"]["Deletion blocks"], {"issues": [], "prs": [], "flags": {}, "note": "no lookup ran"})

    def test_a_cut_known_json_reads_as_a_lookup_that_never_reached_the_specs(self):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "verify.json"), "w") as f:
            json.dump({**VERIFY, "files": ["e2e/test_deletion.go"], "targets": ["Deletion blocks"]}, f)
        with open(os.path.join(d, "known.json"), "w") as f:
            f.write('{"specs": {"Deletion blo')
        argv = ["revise_input.py", "--verify", os.path.join(d, "verify.json"), "--known", os.path.join(d, "known.json"),
                "--out", os.path.join(d, "agent-input.json"), "--github-output", os.path.join(d, "out")]

        def api(path, binary=False):
            if path.endswith("/jobs?per_page=100"):
                return {"jobs": [{"id": 5, "name": "Flake autopilot rerun (flake-autopilot-verify-42-r1-2)"}]}
            return "\n".join(LOG).encode()
        err = io.StringIO()
        with mock.patch.object(sys, "argv", argv), mock.patch.object(revise_input, "gh_api", api), contextlib.redirect_stderr(err):
            revise_input.main()
        with open(os.path.join(d, "agent-input.json")) as f:
            data = json.load(f)
        self.assertEqual(data["known"]["Deletion blocks"], {"issues": [], "prs": [], "flags": {"linear_failed": True}, "note": "the spec was not looked up"},
                         "the revision carries on and hears that the lookup was unavailable")
        self.assertIn("::warning::known.json could not be read", err.getvalue())
        os.unlink(os.path.join(d, "known.json"))
        err = io.StringIO()
        with mock.patch.object(sys, "argv", argv), mock.patch.object(revise_input, "gh_api", api), contextlib.redirect_stderr(err):
            revise_input.main()
        with open(os.path.join(d, "agent-input.json")) as f:
            data = json.load(f)
        self.assertEqual(data["known"]["Deletion blocks"]["flags"], {"linear_failed": True}, "a missing file is a failed lookup too")
        self.assertIn("::warning::known.json is missing", err.getvalue())

    def test_the_build_failed_note_is_the_one_verify_fix_writes(self):
        self.assertIs(revise_input.BUILD_FAILED, verify_fix.BUILD_FAILED_NOTE, "a reworded note would otherwise drop the build log from the revise input")

    def test_the_exit_code_annotation_alone_does_not_stand_in_for_the_log(self):
        self.assertEqual(informative(["Process completed with exit code 1.", "flake-lint: e2e/x.go: a fixed delay added"]), ["flake-lint: e2e/x.go: a fixed delay added"])
        self.assertEqual(informative(["Process completed with exit code 2"]), [])

    def test_the_excerpt_budget_is_shared_by_the_distinct_failed_specs(self):
        seen = {}

        def log_lines_of(repo, run_id):
            return LOG
        with mock.patch.object(revise_input, "excerpt_for", lambda lines, name, limit: seen.setdefault(name, limit) and f"<{name}>"):
            build(VERIFY, [], log_lines_of, lambda repo, job_id: [])
        self.assertEqual(seen, {"Deletion blocks": MAX_EXCERPT_CHARS // 2, "Deletion allows": MAX_EXCERPT_CHARS // 2})

    def test_a_run_whose_log_cannot_be_read_keeps_the_failure_message(self):
        data = build(VERIFY, [], lambda repo, run_id: [], lambda repo, job_id: [])
        failed = data["verification"]["runs"][1]["failed"]["Deletion blocks"]
        self.assertEqual((failed["failure_message"], failed["job_log_excerpt"]), ("timed out after 30s, password=[redacted]", ""))
        self.assertEqual(data["verification"]["runs"][2]["log_tail"], "")

    def test_the_ginkgo_job_is_found_under_both_of_its_names_and_never_guessed(self):
        def api(path):
            return {"jobs": [{"id": 1, "name": "Resolve filter"}, {"id": 2, "name": "Flake autopilot rerun (flake-autopilot-verify-42-r1-1)"}, {"id": 3, "name": "changes"}]}
        with mock.patch.object(revise_input, "gh_api", api):
            self.assertEqual(ginkgo_job("r", 1)["id"], 2, "a dispatched run names the job after its marker")
        with mock.patch.object(revise_input, "gh_api", lambda path: {"jobs": [{"id": 1, "name": "Resolve filter"}, {"id": 5, "name": "Run Ginkgo E2E tests"}]}):
            self.assertEqual(ginkgo_job("r", 1)["id"], 5)
        with mock.patch.object(revise_input, "gh_api", lambda path: {"jobs": [{"id": 1, "name": "Resolve filter"}]}):
            self.assertIsNone(ginkgo_job("r", 1), "the first job is a preflight, never the log to read")

    def test_main_writes_the_input_and_the_step_outputs(self):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, "verify.json"), "w") as f:
            json.dump({**VERIFY, "files": ["e2e/test_deletion.go"]}, f)
        argv = ["revise_input.py", "--verify", os.path.join(d, "verify.json"), "--out", os.path.join(d, "agent-input.json"), "--github-output", os.path.join(d, "out")]

        def api(path, binary=False):
            if path.endswith("/jobs?per_page=100"):
                return {"jobs": [{"id": 1, "name": "Resolve filter"}, {"id": 5, "name": "Flake autopilot rerun (flake-autopilot-verify-42-r1-2)"}]}
            return "\n".join(LOG).encode()
        with mock.patch.object(sys, "argv", argv), mock.patch.object(revise_input, "gh_api", api):
            revise_input.main()
        with open(os.path.join(d, "agent-input.json")) as f:
            data = json.load(f)
        self.assertEqual(data["pr"]["files"], ["e2e/test_deletion.go"])
        self.assertIn("Deletion [It] blocks [pr]", data["verification"]["runs"][1]["failed"]["Deletion blocks"]["job_log_excerpt"])
        with open(os.path.join(d, "out")) as f:
            out = f.read()
        for name in ("schema<<", "prompt<<", "input-file<<"):
            self.assertIn(name, out)
        self.assertIn(revise_input.prompt("loft-sh/loft-enterprise"), out, "the prompt names the repository of the PR")
        self.assertIn("correct your fix on the same branch or say why you cannot", PROMPT_TEMPLATE)


if __name__ == "__main__":
    unittest.main()
