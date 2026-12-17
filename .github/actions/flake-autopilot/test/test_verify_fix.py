import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import collect_nightly  # noqa: E402
import known_issues  # noqa: E402
import rerun_specs  # noqa: E402
import verify_fix  # noqa: E402
from verify_fix import (BUILD_FAILED_NOTE, SECTION_END, SECTION_START, STATUS_END, STATUS_START, check_failures, comment_text, feature_runs, lint,  # noqa: E402
                        pr_checks, pr_specs, request_review, skip_reason, verdict_of, with_status, with_verification)

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")
LINT = os.path.join(os.path.dirname(__file__), "fixtures", "flake-lint.sh")
REPO = "loft-sh/loft-enterprise"
PR = {"number": 42, "url": "https://github.com/loft-sh/loft-enterprise/pull/42", "branch": "flake-fixer/99-feature-deletion",
      "sha": "abc123def456", "base_sha": "base000", "head_repo": REPO, "author": "vcluster-qa-bot[bot]", "state": "open", "draft": True,
      "body": "Opened by the flake fixer bot.\n\n## Spec\n\n`Deletion blocks`\n`e2e/x.go:1`, failed 1 of the last 14 nightlies.\n\n## Verify\n\n`/test-e2e feature: containsAny deletion`\n"}
URL = "https://github.com/loft-sh/loft-enterprise/actions/runs/{run}/job/{job}"
COMMENT_URL = "https://github.com/loft-sh/loft-enterprise/pull/42#issuecomment-9"


BEFORE_ALL_FAILED = "Spec skipped because a BeforeAll node failed"


def run(n=1, failed=None, passed=5, status="completed", conclusion="success", note="", suite=None, run_id=None, targets=None, skipped_because=None, failed_in=None):
    targets = {"Deletion blocks": "passed"} if targets is None else targets
    return {"n": n, "id": run_id if run_id is not None else 100 + n, "url": f"https://x/runs/{run_id if run_id is not None else 100 + n}", "status": status,
            "conclusion": conclusion, "passed": passed, "failed": failed or {}, "suite_failures": suite or [], "note": note, "targets": targets,
            "skipped_because": {name: BEFORE_ALL_FAILED for name, st in targets.items() if st == "skipped"} if skipped_because is None else skipped_because,
            "failed_in": failed_in or {}}


def lost_run(run_id=None, failed=None):
    """Run 3 of #9652's round 1: the container's setup failed on a sibling spec and the fixed spec was skipped."""
    return run(3, failed=failed or {"Deletion deploys": "OutOfSync"}, passed=0, conclusion="failure", targets={"Deletion blocks": "skipped"},
               note="the fixed spec did not run: `Deletion blocks` skipped", run_id=run_id)


def check(name="unit", status="completed", conclusion="success", run_id=7, job_id=1, check_id=None):
    return {"id": check_id or run_id * 10 + job_id, "name": name, "status": status, "conclusion": conclusion,
            "url": URL.format(run=run_id, job=job_id), "run_id": run_id, "job_id": job_id}


def result(runs, checks, round_no=1, verdict=None, **more):
    r = {"repo": REPO, "pr": 42, "round": round_no, "runs": runs, "checks": checks, "check_failures": [], "lint": [], **more}
    r["verdict"] = verdict or verdict_of(runs, checks)
    return r


def outputs(text):
    """The step outputs the script wrote, in GitHub's heredoc form."""
    return {m.group(1): m.group(3) for m in re.finditer(r"^(\S+)<<(\S+)\n(.*?)\n\2$", text, re.M | re.S)}


class SettingsTest(unittest.TestCase):
    def test_both_workflows_carry_the_settings_the_scripts_default_to(self):
        expected = {"FLAKE_AUTOPILOT_NIGHTLY_WORKFLOW": "E2E Ginkgo nightly tests", "FLAKE_AUTOPILOT_NIGHTLY_WORKFLOW_FILE": "e2e-ginkgo-nightly.yaml",
                    "FLAKE_AUTOPILOT_REPORT_ARTIFACT": collect_nightly.REPORT_ARTIFACT, "FLAKE_AUTOPILOT_E2E_WORKFLOW": rerun_specs.WORKFLOW,
                    "FLAKE_AUTOPILOT_E2E_OPTIONAL_INPUTS": rerun_specs.OPTIONAL_INPUTS, "FLAKE_AUTOPILOT_IGNORED_LABELS": "",
                    "FLAKE_AUTOPILOT_IGNORED_LABEL_PREFIXES": "", "FLAKE_AUTOPILOT_RERUN_SKIP_LABELS": "", "FLAKE_AUTOPILOT_LINT": "hack/flake-lint.sh",
                    "FLAKE_AUTOPILOT_TEST_ROOTS": "e2e/", "FLAKE_AUTOPILOT_PATH_MAP": "", "FLAKE_AUTOPILOT_RELEASE_BRANCH_FORMAT": "release-X.Y"}
        for name in ("flake-autopilot.yaml", "flake-autopilot-verify.yaml"):
            with open(os.path.join(WORKFLOWS, name)) as f:
                text = f.read()
            block = re.search(r"^env:\n((?:  \S.*\n)+)", text, re.M).group(1)
            mapped = {k: v.strip() for k, v in (line.strip().split(": ", 1) for line in block.splitlines())}
            defaults = {m.group(1): m.group(2) for m in re.finditer(r"^      ([a-z0-9-]+):\n(?:        .*\n)*?        default: \"([^\"]*)\"\n", text, re.M)}
            got = {key: defaults[re.fullmatch(r"\$\{\{ inputs\.([a-z0-9-]+) \}\}", value).group(1)] for key, value in mapped.items() if key.startswith("FLAKE_AUTOPILOT_")}
            self.assertEqual(got, expected, f"{name}: every setting is an input whose default is the script default, mapped into env")
        with open(os.path.join(os.path.dirname(__file__), "..", "fetch-report.sh")) as f:
            script = f.read()
        self.assertIn("${FLAKE_AUTOPILOT_NIGHTLY_WORKFLOW-E2E Ginkgo nightly tests}", script, "a setting that is present but empty stays empty there too")
        self.assertIn("${FLAKE_AUTOPILOT_REPORT_ARTIFACT-ginkgo-report}", script)
        for name in ("flake-autopilot.yaml", "flake-autopilot-verify.yaml"):
            with open(os.path.join(WORKFLOWS, name)) as f:
                self.assertNotIn("github-app-repository: loft-sh/", f.read(), f"{name}: the app repository is the workflow's own")

    def test_the_feature_runs_are_not_dispatched_where_the_e2e_workflow_cannot_name_them(self):
        with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_E2E_OPTIONAL_INPUTS": "compose-with-pr"}, clear=False), mock.patch.object(verify_fix, "dispatch", wraps=verify_fix.dispatch) as d:
            with self.assertRaises(RuntimeError) as refused:
                verify_fix.feature_runs(REPO, PR, "feature: containsAny deletion", 1, 1, 1)
        self.assertIn("run-label", str(refused.exception))
        self.assertEqual(d.call_count, 1, "the first dispatch refuses before anything reaches gh")

    def test_a_red_check_is_read_as_a_feature_run_only_when_it_comes_from_the_repositorys_e2e_workflow(self):
        check = {"id": 9, "name": "e2e", "status": "completed", "conclusion": "failure", "url": "u", "run_id": 55, "job_id": 1}
        api = lambda path, **kw: {"path": ".github/workflows/e2e.yaml"} if path.endswith("/actions/runs/55") else []
        failures = lambda repo, run_id: ({"Deletion blocks": "x"}, [], 0, "", {}, {}, {}, {})
        with mock.patch.object(verify_fix, "gh_api", api), mock.patch.object(verify_fix, "report_failures", failures):
            self.assertEqual(verify_fix.check_failures("o/r", [check])[0]["failed"], {}, "another repository's e2e workflow is not loft-enterprise's: annotations, not a report")
            with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_E2E_WORKFLOW": "e2e.yaml"}, clear=False):
                self.assertEqual(verify_fix.check_failures("o/r", [check])[0]["failed"], {"Deletion blocks": "x"})


class LostRunTest(unittest.TestCase):
    def test_a_run_whose_setup_failed_before_the_fixed_spec_is_lost_not_failed(self):
        lost = lost_run()
        self.assertTrue(verify_fix.lost_setup(lost))
        self.assertFalse(verify_fix.unrelated_only(lost))
        self.assertFalse(verify_fix.fix_failed([lost]))
        self.assertEqual(verdict_of([lost], [check()]), "failed", "before the re-run the round is not ready")
        self.assertFalse(verify_fix.lost_setup(run(3, failed={"Deletion deploys": "x"}, passed=57)), "the fixed spec passed: unrelated, not lost")
        self.assertFalse(verify_fix.lost_setup(dict(lost, twice=["Deletion deploys"])), "lost the same way twice: the fix may have broken the setup")
        self.assertFalse(verify_fix.lost_setup(dict(lost, lost_twice=True)), "lost in both attempts: the agent looks")
        self.assertTrue(verify_fix.run_needs_the_agent(dict(lost, failed={}, lost_twice=True)))
        self.assertFalse(verify_fix.lost_setup(dict(lost, status="timeout")))
        self.assertFalse(verify_fix.lost_setup(dict(lost, skipped_because={"Deletion blocks": "requires enabled license server"})),
                         "the fixed spec skipped itself for its environment next to a failure elsewhere: nothing lost")
        self.assertFalse(verify_fix.lost_setup(dict(lost, skipped_because={"Deletion blocks": "Spec skipped because Skip() was called in BeforeAll"})),
                         "a Skip() in the container's setup is the spec's own choice too")
        self.assertTrue(verify_fix.lost_setup(dict(lost, skipped_because={"Deletion blocks": "Spec skipped because an earlier spec in an ordered container failed"})),
                        "an earlier spec of the Ordered container failing is the setup's doing")
        self.assertTrue(verify_fix.lost_setup(dict(lost, targets={"Deletion blocks": "skipped", "Deletion other": "passed"})),
                        "a PR for two specs, one passed and the setup skipped the other: the run is still lost, and dispatched again")
        self.assertFalse(verify_fix.lost_setup(dict(lost, targets={"Deletion blocks": "skipped", "Deletion other": "failed"})), "the other fixed spec failed: the fixer looks")
        self.assertFalse(verify_fix.lost_setup(dict(lost, skipped_because={})), "without the skip reason nothing is lost: the fixer looks, as before")
        self.assertFalse(verify_fix.lost_setup(dict(lost, targets={"Deletion blocks": "failed"})))
        self.assertFalse(verify_fix.lost_setup(dict(lost, targets={"Deletion blocks": "not run"})), "a spec the filter never reached is not a setup failure")
        self.assertFalse(verify_fix.lost_setup(dict(lost, suite_failures=["boom"])))
        self.assertFalse(verify_fix.lost_setup(dict(lost, failed={})))
        self.assertEqual(verify_fix.why_lines(result([lost], [check()]), links=False),
                         ["The fixed spec never ran in run 3: its container's setup failed on `Deletion deploys`"])

    def test_the_first_spec_of_an_ordered_container_failing_in_its_before_all_is_lost_too(self):
        first_it = run(3, failed={"Deletion blocks": "[BeforeAll] the platform never became ready\nmore"}, passed=0, conclusion="failure",
                       targets={"Deletion blocks": "failed"}, failed_in={"Deletion blocks": "BeforeAll"})
        self.assertTrue(verify_fix.lost_setup(first_it), "Ginkgo reports a BeforeAll failure on the container's first spec, which never ran")
        self.assertEqual(verify_fix.lost_targets(first_it), ["Deletion blocks"])
        self.assertFalse(verify_fix.fix_failed([first_it]))
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed_in={"Deletion blocks": "It"})), "a failure in the It itself is the fixed spec failing")
        for state in ("panicked", "timedout"):
            self.assertTrue(verify_fix.lost_setup(dict(first_it, targets={"Deletion blocks": state})), f"a BeforeAll that {state} is reported on the first spec too, which never ran")
            code, calls, saved, _ = VerifyMainTest.main_with(self, [run(1), run(2), dict(first_it, targets={"Deletion blocks": state})], [check()], runs_again=[run(3, run_id=203)])
            self.assertEqual((code, saved["verdict"], saved["runs_rerun"][0]["lost"]), (0, "ready", True), state)
        self.assertFalse(verify_fix.lost_setup(dict(first_it, targets={"Deletion blocks": "interrupted"})), "an interrupted run is not a setup failure")
        fixed_there = dict(first_it, nightly_error={"Deletion blocks": "Timed out after 30.000s. The function passed to Eventually failed at e2e/x.go:12 with: the platform never became ready"})
        self.assertEqual(verify_fix.failure_core("Timed out after 30.000s.\nThe function passed to Eventually failed at /home/runner/work/x/e2e/x.go:12 with:\nthe platform never became ready\nExpected\n    <bool>: false\nto be true"),
                         "the platform never became ready", "Gomega's wrapping carries no cause")
        generic_run = dict(first_it, failed={"Deletion blocks": "Timed out after 30.000s.\nThe function passed to Eventually failed at e2e/x.go:40 with:\nthe datasource is not listed yet"})
        for header in ("Timed out after 30.000s.", "Failed after 2.294s. Expected <int>: 403 to equal <int>: 200", "boom"):
            self.assertTrue(verify_fix.lost_setup(dict(generic_run, nightly_error={"Deletion blocks": header})),
                            f"a nightly error of only Gomega's wrapping ({header!r}) matches nothing: an unrelated setup timeout is still a lost run")
        self.assertTrue(verify_fix.lost_setup(dict(generic_run, nightly_error={"Deletion blocks": "Timed out after 30.000s. The function passed to Eventually failed at e2e/x.go:12 with: the platform never became ready"})),
                        "two timeouts with different causes are different failures")
        unexpected = ('Unexpected error:\n    <*url.Error | 0xc0004a2120>: {\n        Op: "Get",\n        URL: "http://localhost:8080/healthz",\n        Err: <*net.OpError | 0xc0003>: {...},\n    }\n'
                      '    Get "http://localhost:8080/healthz": dial tcp 127.0.0.1:8080: connect: connection refused\noccurred')
        self.assertEqual(verify_fix.failure_core(unexpected), 'op: "get", url: "http://localhost:8080/healthz", err: {...}, get "http://localhost:8080/healthz": dial tcp <addr>: connect: connection refused',
                         "the cause behind Gomega's type names is kept, the wrapper words and braces go, the address is masked")
        errstring = 'Unexpected error:\n    <*errors.errorString | 0xc00012>: {\n        s: "the platform never became ready",\n    }\n    the platform never became ready\noccurred'
        self.assertEqual(verify_fix.failure_core(errstring), "the platform never became ready")
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": errstring}, nightly_error={"Deletion blocks": "Unexpected error: <*errors.errorString | 0xc0001>: the platform never became ready occurred"})),
                         "the same cause in Gomega's Unexpected error form is the fix failing")
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": unexpected}, nightly_error={"Deletion blocks": "Unexpected error: <*errors.errorString>: the platform never became ready occurred"})),
                        "two different causes under the same wrapper stay different")
        url = "https://loft-enterprise-e2e-9f3c2a1b7d.platform.test.loft.sh/kubernetes/management/apis/management.loft.sh/v1/virtualclusterinstances/default/vci-a/status"
        refused = f'Unexpected error: <*url.Error | 0xc0001>: Get "{url}": dial tcp 10.0.12.7:443: connect: connection refused occurred'
        cert = f'Unexpected error:\n    <*url.Error | 0xc0002>: {{...}}\n    Get "{url}": x509: certificate signed by unknown authority\noccurred'
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": cert}, nightly_error={"Deletion blocks": refused})),
                        "a long request URL shared by both messages is not the cause: a certificate error after it is a different setup failure, so the run is retried")
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": cert}, nightly_error={"Deletion blocks": cert.replace("\n", " ")})), "the same URL with the same cause is the fix failing")
        other_pod = refused.replace("10.0.12.7:443", "10.0.12.9:443").replace("0xc0001", "0xc0009")
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": other_pod}, nightly_error={"Deletion blocks": refused})),
                         "a different pod address and pointer id in the same connection refused is the same cause: the fix did not hold")
        self.assertEqual(verify_fix.failure_core("dial tcp 10.0.12.9:443 at 0xc0009 id 3f1c0a9d2e4b7c6d5e1f: refused"), "dial tcp <addr> at <hex> id <hex>: refused")
        webhook = 'failed calling webhook "vcluster.loft.sh": Post "https://loft-webhook.loft.svc:443/validate?timeout=10s": dial tcp 10.96.0.14:443: connect: connection refused'
        deadline = 'failed calling webhook "vcluster.loft.sh": Post "https://loft-webhook.loft.svc:443/validate?timeout=10s": context deadline exceeded'
        stamped = {"terms": [webhook[:80].rsplit(" ", 1)[0], "connection refused"]}  # what known_issues.message_keys stamps: the cut first line and its last clause
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": deadline}, nightly_error={"Deletion blocks": stamped})),
                        "with only the stamped terms, the shared webhook text is not enough: the last clause is missing, so the run is retried")
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": webhook.replace("10.96.0.14", "10.96.0.21")}, nightly_error={"Deletion blocks": stamped})),
                         "every stamped term in the failure, the last clause included: the fix failing")
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": webhook}, nightly_error={"Deletion blocks": {"terms": ["Timed out after 30.000s."]}})),
                        "a stamped term that is only Gomega's wrapping leaves the error unknown: retried")
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": webhook}, nightly_error={"Deletion blocks": {"terms": []}})))
        stamped_body = ('## Spec\n`Deletion blocks`\n`e2e/x.go:1`\n<!-- flake-autopilot-specs {"specs": [{"full_name": "Deletion blocks", "keys": [{"kind": "name", "term": "Deletion blocks"}, '
                        '{"kind": "message", "term": "failed calling webhook"}, {"kind": "message", "term": "connection refused"}]}]} -->\n')
        self.assertEqual(verify_fix.nightly_errors(stamped_body), {"Deletion blocks": {"terms": ["failed calling webhook", "connection refused"]}}, "no error in the body: every stamped error term travels")

        self.assertFalse(verify_fix.lost_setup(fixed_there), "the BeforeAll fails the way the nightly did: the fix is in that BeforeAll and it did not hold")
        self.assertTrue(verify_fix.fix_failed([fixed_there]))
        self.assertTrue(verify_fix.lost_setup(dict(first_it, nightly_error={"Deletion blocks": "query refused: forbidden: forbidden"})), "a different setup failure is a lost run")
        self.assertTrue(verify_fix.lost_setup(dict(first_it, nightly_error={"Deletion other": "the platform never became ready"})), "another spec's nightly error says nothing")
        code, calls, saved, _ = VerifyMainTest.main_with(self, [run(1), run(2), fixed_there], [check()], runs_again=[run(3, run_id=203)])
        self.assertEqual((saved["verdict"], [c[:2] for c in calls]), ("failed", [("feature_runs",), ("pr", "edit"), ("pr", "comment")]), "no second dispatch: the fixer looks")
        body = ("## Spec\n`Deletion blocks`\n`e2e/x.go:1`, failed 3 of the last 14 nightlies (`the platform never became ready`, at :12).\n"
                "`Deletion keeps`\n`e2e/x.go:2`\nError: timed out waiting for the cluster to be gone: still has finalizers\n`Deletion other`\n`e2e/x.go:3`\n## Root cause\n`a quoted phrase that is not an error`\n")
        self.assertEqual(verify_fix.nightly_errors(body), {"Deletion blocks": "the platform never became ready", "Deletion keeps": "timed out waiting for the cluster to be gone: still has finalizers"},
                         "the Error: line or the quoted phrase under each name, never a path and nothing from the other sections")
        self.assertEqual(verify_fix.run_result("r", 3, {"status": "queued"}, ["Deletion blocks"], verify_fix.nightly_errors(body))["nightly_error"], {"Deletion blocks": "the platform never became ready"})
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed_in={})), "without the node type nothing is lost: the fixer looks, as before")
        self.assertFalse(verify_fix.lost_setup(dict(first_it, targets={"Deletion blocks": "failed", "Deletion other": "failed"}, failed={"Deletion blocks": "x", "Deletion other": "y"})),
                         "the other fixed spec failed on its own")
        self.assertEqual(verify_fix.why_lines(result([first_it], [check()]), links=False),
                         ["The fixed spec never ran in run 3: its container's setup failed in its `BeforeAll` ([BeforeAll] the platform never became ready)"])
        code, calls, saved, _ = VerifyMainTest.main_with(self, [run(1), run(2), first_it], [check()], runs_again=[run(3, run_id=203)])
        self.assertEqual((code, saved["verdict"], [r["id"] for r in saved["runs"]]), (0, "ready", [101, 102, 203]), "dispatched again once, and the green second attempt makes the round")
        self.assertEqual((saved["runs_rerun"][0]["lost"], saved["runs_rerun"][0]["setup"]), (True, "in its `BeforeAll` ([BeforeAll] the platform never became ready)"))
        self.assertIn("- Run 3 was re-run once: its first attempt [103](https://x/runs/103) failed in setup before the fixed spec ran, in its `BeforeAll` ([BeforeAll] the platform never became ready)",
                      calls[-1][-1], "the facts bullet never says the setup failed on the fixed spec itself")
        self.assertNotIn("setup failed on `Deletion blocks`", calls[-1][-1])
        twice = run(3, failed={"Deletion blocks": "[BeforeAll] the platform never became ready"}, passed=0, conclusion="failure", targets={"Deletion blocks": "failed"},
                    failed_in={"Deletion blocks": "BeforeAll"}, run_id=203)
        code, calls, saved, _ = VerifyMainTest.main_with(self, [run(1), run(2), first_it], [check()], runs_again=[twice])
        self.assertEqual((saved["verdict"], saved["runs"][2].get("lost_twice")), ("failed", True), "a BeforeAll that fails in both attempts may be one the fix broke")
        self.assertIn("never ran in either attempt of [run 3](https://x/runs/203): its container's setup failed in its `BeforeAll` ([BeforeAll] the platform never became ready)", calls[-1][-1])
        self.assertIn("failed in setup before the fixed spec ran, in its `BeforeAll` ([BeforeAll] the platform never became ready), and the second attempt did not reach it either", calls[-1][-1])
        note = verify_fix.unrelated_note({"unrelated": [{"n": 3, "id": 103, "url": "https://x/runs/103", "specs": ["Fleet Grafana bounds"], "first_specs": ["Fleet Grafana bounds"]}],
                                          "runs_rerun": [{"n": 3, "id": 103, "url": "https://x/runs/103", "failed": ["Fleet Grafana bounds"],
                                                          "lost_retry": {"id": 203, "url": "https://x/runs/203", "failed": ["Deletion blocks"], "setup": "in its `BeforeAll` (boom)"}}]}, "eng-qa")
        self.assertIn("its second attempt never reached the fixed spec, its setup failed in its `BeforeAll` (boom) ([first](https://x/runs/103), [second](https://x/runs/203))", note)
        old = verify_fix.unrelated_note({"unrelated": [{"n": 3, "id": 103, "url": "u", "specs": ["A"], "first_specs": ["A"]}],
                                         "runs_rerun": [{"n": 3, "id": 103, "url": "u", "failed": ["A"], "lost_retry": {"id": 203, "url": "v", "failed": ["Deletion deploys"]}}]}, "eng-qa")
        self.assertIn("its setup failed on `Deletion deploys` (", old, "a result written before the phrase still reads")


class VerdictTest(unittest.TestCase):
    def test_stamped_terms_count_only_with_the_nightlys_last_clause_and_never_cut_inside_an_id(self):
        from known_issues import message_keys
        first_it = run(3, failed={"Deletion blocks": "x"}, passed=0, conclusion="failure", targets={"Deletion blocks": "failed"}, failed_in={"Deletion blocks": "BeforeAll"})
        eof = 'failed calling webhook "vcluster.loft.sh": Post "https://loft-webhook.loft.svc:443/validate?timeout=10s": EOF'
        terms = message_keys(eof)
        self.assertEqual(terms, ['failed calling webhook "vcluster.loft.sh": Post'], "a last clause too short to stamp leaves the cut head alone")
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": eof.replace("EOF", "context deadline exceeded")}, nightly_error={"Deletion blocks": {"terms": terms}})),
                        "the head alone is the shared request text, not a cause: unknown, so a different failure on it is retried")
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": eof}, nightly_error={"Deletion blocks": {"terms": terms}})),
                        "the identical failure reads as unknown too: one retry, and a second loss hands it to the fixer")
        long_id = "create vcluster: admission webhook denied the request for virtualclusterinstance with owner id 3f1c0a9d2e4b7c6d5e1f00aa77 in project default"
        terms = message_keys(long_id)
        self.assertEqual(len(terms), 2)
        self.assertTrue(terms[1].endswith("owner id"), terms)
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": long_id}, nightly_error={"Deletion blocks": {"terms": terms}})),
                         "the last clause is cut at a word, so the identical failure with a long id still reads as the fix failing")
        url_id = "get status of the virtual cluster instance: https://loft.loft.svc/kubernetes/management/apis/v1/virtualclusterinstances/3f1c0a9d-2e4b-4c6d-8e1f-00aa77bb99cc"
        url_terms = message_keys(url_id)
        self.assertEqual(url_terms[1], "https://loft.loft.svc/kubernetes/management/apis/v1/virtualclusterinstances", "a spaceless clause is cut at a path separator, never inside the id")
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": url_id}, nightly_error={"Deletion blocks": {"terms": url_terms}})), "the identical failure on that path is the fix failing")
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": url_id.replace("virtualclusterinstances/3f1c0a9d-2e4b-4c6d-8e1f-00aa77bb99cc", "projects/x")}, nightly_error={"Deletion blocks": {"terms": url_terms}})),
                        "a failure on another path is a different one and the run is retried")
        x = "the update was rejected for the instance by https://loft.loft.svc:443/apis/v1/x"
        x = x + "x" * (79 - len(x))
        equals = "sync vcluster: " + x + "=e2e-3f1c0a9d2e4b7c6d5e1f00aa77-vcluster&project=default"
        eq_terms = message_keys(equals)
        self.assertEqual((len(eq_terms), eq_terms[1].endswith("=")), (2, False), "a clause cut at = drops the =, so it is never an 80-character term taken for an old cut")
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": equals}, nightly_error={"Deletion blocks": {"terms": eq_terms}})), "the identical failure is the fix failing")
        url_only = "wait for the virtual cluster: https://e2e-3f1c0a9d-2e4b-4c6d-8e1f-00aa77bb99cc-vcluster.p-default.svc.cluster.local:8443/readyz"
        self.assertEqual(message_keys(url_only), ["wait for the virtual cluster"], "a clause cut down to `https` is too short to mean anything: the head alone is stamped")
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": long_id.replace("denied the request for", "timed out validating")}, nightly_error={"Deletion blocks": {"terms": terms}})))
        no_clause = "the virtual cluster instance never reported a ready condition within the deadline of the first rollout wait at all"
        self.assertEqual(len(message_keys(no_clause)), 1, "a long line without a clause stamps the cut first line once, not twice")
        twice = {"terms": [message_keys(no_clause)[0], message_keys(no_clause)[0]]}
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": no_clause}, nightly_error={"Deletion blocks": twice})),
                        "a stamp from before this change that repeats the head is still the head alone: unknown, retried")
        quoted_uuid = 'create instance: virtualclusterinstances.management.loft.sh "e2e-3f1c0a9d-2e4b-4c6d-8e1f-00aa77bb99cc-vcluster" not found'
        terms = message_keys(quoted_uuid)
        self.assertEqual(terms, ["create instance: virtualclusterinstances.management.loft.sh"], "a last clause cut back to the head's own resource name names no cause: the head alone travels")
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": quoted_uuid.replace("not found", "already exists")}, nightly_error={"Deletion blocks": {"terms": terms}})),
                        "so a different failure on the same resource is retried, as it is with the Error: line")
        full = "admission webhook denied the request for virtualclusterinstance uid 3f1c0a9d-2e4b-4c6d-8e1f-00aa77bb99cc"
        old_stamp = {"terms": ["create vcluster: " + full[:63], full[:80]]}  # written before the word cut: the clause ends inside the id
        self.assertTrue(old_stamp["terms"][1].endswith("3f1c0a9d-2e4"))
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": "create vcluster: " + full}, nightly_error={"Deletion blocks": old_stamp})),
                         "a stamp from before the word cut drops its partial last token, so the identical failure still reads as the fix failing")
        resource = 'virtualclusterinstances.management.loft.sh "e2e-3f1c0a9d-2e4b-4c6d-8e1f-00aa77bb99cc-vcluster" not found'
        old_resource_stamp = {"terms": ["create instance: virtualclusterinstances.management.loft.sh", resource[:80]]}  # before the word cut: the clause ends inside the quoted id
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": "create instance: " + resource.replace("not found", "already exists")}, nightly_error={"Deletion blocks": old_resource_stamp})),
                        "an old stamp whose trimmed clause is only the resource name the head already holds is the head alone: a different failure on it is retried")
        comma = "the control plane of the virtual cluster instance never became ready in time, so the setup gave up waiting for it"
        self.assertEqual(message_keys(comma), ["the control plane of the virtual cluster instance never became ready in time"], "a cut that lands after a comma stamps the head once, without the comma")
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": comma.replace("so the setup gave up waiting for it", "so the syncer restarted and lost its lease")},
                                                   nightly_error={"Deletion blocks": {"terms": [message_keys(comma)[0], message_keys(comma)[0] + ","]}})),
                        "a stamp from before this change with the comma kept is still the head alone: retried")
        short = "create vcluster: the platform never became ready"
        self.assertEqual(message_keys(short), [short, "the platform never became ready"], "a short line keeps its uncut last clause next to the whole line")
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": short}, nightly_error={"Deletion blocks": {"terms": message_keys(short)}})),
                         "the uncut clause says the head is the whole line: the identical failure is the fix failing")
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": "create vcluster: the platform rejected the request"}, nightly_error={"Deletion blocks": {"terms": message_keys(short)}})))
        repeated = "connection refused: dial tcp 10.0.0.1:443 while fetching the platform configuration from the api server: connect: connection refused"
        self.assertEqual(len(message_keys(repeated)), 1, "an uncut last clause that the cut head already holds is not stamped")
        prefix_only = {"terms": [message_keys(repeated)[0], "connection refused"]}  # a stamp from before this change
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": repeated.replace("connect: connection refused", "connect: i/o timeout")}, nightly_error={"Deletion blocks": prefix_only})),
                        "a clause inside a cut head is the head alone: a different failure that shares the prefix is retried")
        one_line = "dial tcp: lookup loft-webhook.loft.svc on 10.96.0.10:53: no such host"
        self.assertEqual(message_keys(one_line), [one_line], "a short line with no clause long enough to stamp is one term, the whole line")
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": one_line}, nightly_error={"Deletion blocks": {"terms": message_keys(one_line)}})),
                         "one term that is the whole live failure is the fix failing, not a lost run")
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": one_line.replace("10.96.0.10", "10.96.0.12")}, nightly_error={"Deletion blocks": {"terms": message_keys(one_line)}})),
                         "the same line with another resolver address too")
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": one_line + ": server misbehaving"}, nightly_error={"Deletion blocks": {"terms": message_keys(one_line)}})),
                        "a longer failure that only starts with that line stays unknown")
        eighty = "dial tcp: lookup loft-webhook" + "x" * (80 - len("dial tcp: lookup loft-webhook.loft.svc on 10.96.0.10:53: no such host")) + ".loft.svc on 10.96.0.10:53: no such host"
        self.assertEqual((len(eighty), message_keys(eighty)), (80, [eighty]), "a line of exactly 80 characters with no clause to stamp is one whole term")
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": eighty}, nightly_error={"Deletion blocks": {"terms": [eighty]}})),
                         "an 80-character whole line is not an old cut: the identical failure is the fix failing")
        image = "invalid image name registry.example.com/loft/platform/" + "x" * (80 - len("invalid image name registry.example.com/loft/platform/"))
        self.assertEqual((len(image), message_keys(image)), (80, [image]))
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": image}, nightly_error={"Deletion blocks": {"terms": [image]}})),
                         "the whole 80-character term is compared, never a trimmed head that is too short to count")
        labels = "the sync of the instance stopped" + "x" * (80 - len("the sync of the instance stopped, a remote resource is missing labels")) + ", a remote resource is missing labels"
        self.assertEqual(len(labels), 80)
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": labels[:-len(" labels")]}, nightly_error={"Deletion blocks": {"terms": [labels]}})),
                        "a live error that is the stamped line without its last word is a different failure: full equality, no trimmed match")
        webhook80 = 'Post "https://loft-webhook.loft.svc:443/validate?timeout=10s&name=' + "x" * (80 - len('Post "https://loft-webhook.loft.svc:443/validate?timeout=10s&name=": EOF')) + '": EOF'
        self.assertEqual((len(webhook80), message_keys(webhook80)), (80, [webhook80]))
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": webhook80}, nightly_error={"Deletion blocks": {"terms": [webhook80]}})), "the panel's 80-character EOF line, identical")
        self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": webhook80.replace("EOF", "context deadline exceeded")}, nightly_error={"Deletion blocks": {"terms": [webhook80]}})))
        clause80 = "create vcluster in project tenant-ab for the e2e suite: the referenced vcluster template in project tenant-ab is missing required labels"
        terms = message_keys(clause80)
        self.assertEqual((len(terms), len(terms[1])), (2, 80), "a whole last clause of exactly 80 characters is stamped uncut")
        self.assertFalse(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": clause80}, nightly_error={"Deletion blocks": {"terms": terms}})), "identical: the fix failing")
        for tail in ("required annotations", "required fields", "required"):
            self.assertTrue(verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": clause80.replace("required labels", tail)}, nightly_error={"Deletion blocks": {"terms": terms}})),
                            f"a whole 80-character clause keeps its last word, so `{tail}` is a different failure and the run is retried")

    def test_a_versioned_stamp_carries_the_digest_of_the_nightlys_failure_as_read_here_and_only_that_whole_failure_is_the_fix_failing(self):
        core, cap = verify_fix.failure_core, known_issues.MAX_STAMPED_ERROR
        first_it = run(3, failed={"Deletion blocks": "x"}, passed=0, conclusion="failure", targets={"Deletion blocks": "failed"}, failed_in={"Deletion blocks": "BeforeAll"})

        def entry(nightly):  # what the stamp carries for the nightly's message, as the verification reads it back
            e = known_issues.stamped_error(nightly)
            return {"error": e["error"], "cut": bool(e.get("error_cut")), "sha": e.get("error_sha") or ""}

        def lost(live, nightly):
            return verify_fix.lost_setup(dict(first_it, failed={"Deletion blocks": live}, nightly_error={"Deletion blocks": entry(nightly)}))
        url_id = "get status of the virtual cluster instance: https://loft.loft.svc/kubernetes/management/apis/v1/virtualclusterinstances/3f1c0a9d-2e4b-4c6d-8e1f-00aa77bb99cc"
        self.assertFalse(lost(url_id, url_id), "the identical failure is the fix failing")
        self.assertTrue(lost(url_id + ": context deadline exceeded", url_id), "a lost setup run whose error ends in `: context deadline exceeded` keeps its retry: the shared request alone never matches")
        self.assertTrue(lost(url_id.rsplit(": ", 1)[0], url_id), "a shorter failure the nightly's starts with is unknown too")
        self.assertFalse(lost(url_id.replace("3f1c0a9d-2e4b-4c6d-8e1f-00aa77bb99cc", "0a1b2c3d-4e5f-4a6b-8c7d-112233445566"), url_id), "another instance id in the same failure is the same cause")
        wrapped = f"Timed out after 30.000s.\nThe function passed to Eventually failed at /home/runner/work/x/e2e/x.go:12 with:\n{url_id}\nExpected\n    <bool>: false\nto be true"
        self.assertEqual(core(wrapped), core(url_id), "the stamp holds the failure as this comparison reads it: Gomega's wrapping and the line number carry no cause")
        self.assertFalse(lost(wrapped.replace("x.go:12", "x.go:40"), wrapped))
        self.assertTrue(lost(wrapped, "Timed out after 30.000s."), "a stamp of only Gomega's wrapping reads as nothing, has no digest, and matches nothing")
        summary = "virtual cluster instance e2e-vci never became ready"
        self.assertTrue(lost(summary + ": context deadline exceeded", "Timed out after 30.000s.\nExpected\n    <bool>: false\nto be true"), "a bare assertion knows nothing: the run keeps its retry whatever the body's Error: summary says")
        long = url_id + " because the syncer did not report its state" * 60
        self.assertGreater(len(core(long)), cap)
        self.assertEqual((len(entry(long)["error"]), entry(long)["cut"]), (cap, True), "the text is cut at the cap, for a person")
        self.assertFalse(lost(long, long), "the digest is of the whole reading, so the identical failure matches past the cut")
        self.assertTrue(lost(long.replace("get status", "get spec"), long))
        self.assertTrue(lost(long[:1000], long), "a shorter live failure is another one")
        self.assertTrue(lost("another cause: " + long, long))
        self.assertTrue(lost(long + " and the platform restarted", long), "and so is one that goes on past the cap: the digest sees the whole reading, the cut text does not")
        self.assertTrue(lost(long, long[:known_issues.MAX_STAMPED_ERROR] + "\n[truncated]"), "a stamp from the agent's cut copy has no digest: unknown, so the run is retried")
        line = "the platform never became ready: waiting for the loft pod to report ready in namespace loft\n"
        self.assertFalse(lost(line * 40, line * 25), "repeats fold before the digest")
        cause = ("the platform never became ready: the loft pod reports not ready in namespace loft " * 40).strip()
        gomega = f"Timed out after 30.000s.\nThe function passed to Eventually failed at /home/runner/work/x/e2e/x.go:12 with:\n{cause}\nExpected\n    <bool>: false\nto be true"
        self.assertFalse(lost(gomega, gomega), "a cause longer than the cap after Gomega's wrapping is the whole cause to the digest")
        self.assertTrue(lost(gomega.replace("not ready", "crash looping"), gomega))
        json_tail = "virtual cluster instance never became ready: " + '{"status":' + '"x"' * 700 + "}"
        self.assertFalse(lost(json_tail, json_tail))
        self.assertTrue(lost("virtual cluster instance never became ready: context deadline exceeded", json_tail), "a different cause after the same start, where the nightly's cause was a long token past the cap, is a different failure")
        self.assertTrue(lost(json_tail.replace('"x"}', '"y"}'), json_tail), "a difference at the very end of a long token is seen")
        stamped = {"full_name": "Deletion blocks", "keys": [{"kind": "name", "term": "Deletion blocks"}, {"kind": "message", "term": "get status of the virtual cluster instance"}], **known_issues.stamped_error(url_id)}
        body = known_issues.stamped("## Spec\n`Deletion blocks`\n`e2e/x.go:12`\nError: get status of the virtual cluster instance\n", [stamped])
        self.assertEqual(verify_fix.nightly_errors(body), {"Deletion blocks": entry(url_id)}, "the stamp's failure and digest come before the body's Error: line")
        details = verify_fix.pr_spec_details(body)[0]
        self.assertEqual((details["error"], details["error_sha"], details["file"]), (core(url_id), stamped["error_sha"], "e2e/x.go"))
        body_cut = known_issues.stamped("## Spec\n`Deletion blocks`\n", [{"full_name": "Deletion blocks", "keys": [], **known_issues.stamped_error(long)}])
        self.assertEqual(verify_fix.nightly_errors(body_cut), {"Deletion blocks": entry(long)})
        bare = known_issues.stamped(f"## Spec\n`Deletion blocks`\nError: {summary}\n", [{"full_name": "Deletion blocks", "keys": [], **known_issues.stamped_error("Timed out after 30.000s.")}])
        self.assertEqual(verify_fix.nightly_errors(bare), {"Deletion blocks": {"error": "", "cut": False, "sha": ""}}, "a bare Gomega assertion is stamped empty: the agent's summary does not stand in for the nightly's words")
        legacy = ("## Spec\n`Deletion blocks`\n\n" + '<!-- flake-autopilot-specs {"specs": [{"full_name": "Deletion blocks", "keys": [{"kind": "message", "term": "get status of the virtual cluster instance"}, '
                  '{"kind": "message", "term": "https://loft.loft.svc/kubernetes/management/apis/v1/virtualclusterinstances"}]}]} -->\n')
        self.assertEqual(verify_fix.nightly_errors(legacy), {"Deletion blocks": {"terms": ["get status of the virtual cluster instance", "https://loft.loft.svc/kubernetes/management/apis/v1/virtualclusterinstances"]}},
                         "a stamp from before the version still gives its terms, read by the old rules")

    def test_every_run_and_check_green_is_ready(self):
        self.assertEqual(verdict_of([run(1), run(2), run(3)], [check(), check("e2e", run_id=8)]), "ready")

    def test_a_failed_spec_a_suite_failure_or_a_build_failure_fails_so_the_agent_revises(self):
        self.assertEqual(verdict_of([run(1), run(2, failed={"Deletion blocks": "timed out"}), run(3)], [check()]), "failed")
        self.assertEqual(verdict_of([run(1), run(2, suite=["BeforeSuite failed"], conclusion="failure"), run(3)], [check()]), "failed")
        self.assertEqual(verdict_of([run(1), run(2, conclusion="failure", note=BUILD_FAILED_NOTE), run(3)], [check()]), "failed",
                         "a fix that does not build is the agent's to correct")

    def test_a_red_pr_check_fails(self):
        self.assertEqual(verdict_of([run(1), run(2), run(3)], [check(), check("Flake lint", conclusion="failure", run_id=9)]), "failed")

    def test_a_pending_check_or_no_check_blocks(self):
        self.assertEqual(verdict_of([run(1)], [check(status="in_progress", conclusion=None)]), "blocked")
        self.assertEqual(verdict_of([run(1)], []), "blocked")

    def test_the_fixed_spec_must_have_run_and_passed_in_every_run(self):
        ok = {"Deletion blocks": "passed"}
        self.assertEqual(verdict_of([run(1, targets=ok), run(2, targets=ok), run(3, targets=ok)], [check()]), "ready")
        skipped = run(2, targets={"Deletion blocks": "skipped"}, note="the fixed spec did not run: `Deletion blocks` skipped")
        self.assertEqual(verdict_of([run(1, targets=ok), skipped, run(3, targets=ok)], [check()]), "blocked",
                         "a spec the environment skipped proves nothing; a person decides, not the agent")
        self.assertEqual(verdict_of([run(1, targets={"Deletion blocks": "not run"})], [check()]), "blocked")
        self.assertEqual(verdict_of([run(1, targets={}), run(2), run(3)], [check()]), "blocked", "a run that checked no spec proves nothing")

    def test_the_pr_body_names_the_specs_on_their_own_backticked_lines(self):
        body = ("Opened by the flake fixer bot.\r\n\r\n## Spec\r\n\r\n`Deletion blocks the delete of a cluster with a pod`\r\n"
                "`e2e/test_features/deletion/deletion.go:229`, failed 3 of the last 14 nightlies.\r\n\r\n"
                "- `Deletion keeps the pod`\r\n`abc123def456`\r\n## Root cause\r\nsee `Deletion blocks the delete of a cluster with a pod` above\r\n"
                "## Verify\r\n\r\n`/test-e2e feature: containsAny deletion --focus \"Deletion blocks\"`\r\n")
        self.assertEqual(pr_specs(body), ["Deletion blocks the delete of a cluster with a pod", "Deletion keeps the pod"], "only the Spec section, never the Verify command")
        self.assertEqual(verify_fix.pr_spec_details(body), [{"full_name": "Deletion blocks the delete of a cluster with a pod", "file": "e2e/test_features/deletion/deletion.go", "line": 229},
                                                            {"full_name": "Deletion keeps the pod"}], "the file after the name is the spec's; a sha is not")
        told = ("## Spec\n`Deletion blocks the delete of a cluster with a pod`\n`e2e/test_features/deletion/deletion.go:229`, failed 3 of the last 14 nightlies.\n"
                "Error: timed out waiting for the cluster to be gone: still has finalizers\n\n## Root cause\nError: not this one\n")
        self.assertEqual(verify_fix.pr_spec_details(told)[0]["failure_message"], "timed out waiting for the cluster to be gone: still has finalizers",
                         "a revision's lookup searches Linear by the file and the error, as the nightly's did")
        draft = ("## Spec\n`Fleet Observability Grafana Integration bounds a tenant's metrics queries to what the tenant can see`\n"
                 "`e2e/test_integrations/test_fleet_observability.go:385`, failed 3 of the last 14 nightlies (`query refused: forbidden: forbidden`, 403 instead of 200 for 301 s at :573).\n")
        self.assertEqual(verify_fix.pr_spec_details(draft)[0]["failure_message"], "query refused: forbidden: forbidden", "#9652's shape: the error quoted on the file line, from before the `Error:` line")
        short_path = "## Spec\n`Deletion blocks`\n`e2e/x.go:1`, failed 3 of the last 14 nightlies (`the platform never became ready`, at :12).\n"
        self.assertEqual(verify_fix.pr_spec_details(short_path)[0]["failure_message"], "the platform never became ready", "a short path never pairs with the next backtick")
        stamped = told + '\n<!-- flake-autopilot-specs {"specs": [{"full_name": "Deletion blocks the delete of a cluster with a pod", "file": "e2e/test_features/deletion/deletion.go", "keys": [{"kind": "name", "term": "blocks the delete of a cluster with a pod"}]}]} -->\n'
        self.assertEqual(verify_fix.pr_spec_details(stamped)[0]["keys"], [{"kind": "name", "term": "blocks the delete of a cluster with a pod"}], "the workflow's stamp carries the nightly's own terms")
        self.assertEqual(pr_specs(stamped), ["Deletion blocks the delete of a cluster with a pod"])
        extra = told + '\n<!-- flake-autopilot-specs {"specs": [{"full_name": "Deletion keeps the pod", "keys": [{"kind": "name", "term": "keeps the pod"}]}]} -->\n'
        self.assertEqual(pr_specs(extra), ["Deletion blocks the delete of a cluster with a pod"], "a stamped spec the body does not name is not a target the runs must pass")
        self.assertEqual(pr_specs("## Spec\n\nX should create (e2e/x.go:12)\n"), [], "a name outside backticks is not found, and verify() then blocks")
        self.assertEqual(pr_specs(""), [])

    def test_a_run_without_a_result_blocks(self):
        for bad in (run(2, status="timeout", conclusion=None), run(2, status=None, run_id=None, note="not found"),
                    run(2, note="no report"), run(2, passed=0, note="the filter matched no spec"),
                    run(2, conclusion="failure", note="the run failed outside the specs")):
            self.assertEqual(verdict_of([run(1), bad, run(3)], [check()]), "blocked", bad["note"] or bad["status"])


class LintTest(unittest.TestCase):
    def lint_of(self, diff):
        with mock.patch.object(verify_fix, "gh", lambda *a: diff):
            return lint(REPO, 42, LINT)

    def test_a_clean_diff_passes_and_a_sleep_fails_with_the_lint_line(self):
        clean = "diff --git a/e2e/x.go b/e2e/x.go\n--- a/e2e/x.go\n+++ b/e2e/x.go\n@@ -1 +1 @@\n-\tfoo()\n+\tEventually(foo).Should(Succeed())\n"
        self.assertEqual(self.lint_of(clean), (True, ["flake-lint: clean"]))
        passed, lines = self.lint_of(clean.replace("Eventually(foo).Should(Succeed())", "time.Sleep(time.Second) // password=hunter2"))
        self.assertFalse(passed)
        self.assertEqual(lines, ["::error::flake-lint: e2e/x.go: a fixed delay added"])


class BodyTest(unittest.TestCase):
    def test_the_first_round_starts_the_section_and_the_next_round_is_added_below_it(self):
        one = with_verification(PR["body"], result([run(1, failed={"Deletion blocks": "boom"})], [check()]))
        self.assertTrue(one.startswith(PR["body"]))
        self.assertIn(f"{SECTION_START}\n## Verification\n\n**Round 1: failed** ❌", one)
        self.assertIn("- ❌ [Run 1](https://x/runs/101) · 5 of 6 passed, failed: `Deletion blocks`", one)
        self.assertIn("- ✅ PR checks · 1 of 1 green", one)
        two = with_verification(one, result([run(1), run(2), run(3)], [check()], round_no=2))
        self.assertEqual((two.count(SECTION_START), two.count("## Verification")), (1, 1))
        self.assertLess(two.index("**Round 1: failed**"), two.index("**Round 2: ready**"))
        self.assertTrue(two.rstrip().endswith(SECTION_END))

    def test_a_lint_round_and_a_blocked_round_show_their_reason(self):
        text = with_verification("", result([], [], verdict="failed", lint=["::error::flake-lint: e2e/x.go: a fixed delay added"]))
        self.assertIn("- ❌ Flake lint · flake-lint: e2e/x.go: a fixed delay added", text)
        self.assertNotIn("PR checks", text)
        text = with_verification("", result([], [], verdict="blocked", reason="files outside `e2e/`: `pkg/x.go`"))
        self.assertIn("**Round 1: blocked** 🙋\n- files outside `e2e/`: `pkg/x.go`", text)

    def test_red_checks_are_linked(self):
        text = with_verification("", result([run(1)], [check(), check("Flake lint", conclusion="failure", run_id=9)]))
        self.assertIn("- ❌ PR checks · 1 of 2 green, red: [Flake lint](" + URL.format(run=9, job=1) + ")", text)

    def test_the_status_line_sits_at_the_top_of_the_body_and_is_replaced_not_repeated(self):
        one = with_status("Opened by the bot.\r\n\r\n## Spec\r\n", "🔄 **Status:** round 1 failed")
        self.assertTrue(one.startswith(f"{STATUS_START}\n> 🔄 **Status:** round 1 failed\n{STATUS_END}\n\nOpened by the bot."), one)
        two = with_status(one, "✅ **Status:** ready")
        self.assertEqual((two.count(STATUS_START), two.count("Status:")), (1, 1))
        self.assertIn("> ✅ **Status:** ready", two)
        self.assertNotIn("round 1 failed", two)
        self.assertIn("## Spec", two)


class ReviewTest(unittest.TestCase):
    def test_the_team_is_asked_with_the_app_token(self):
        calls = []
        with mock.patch.object(verify_fix, "gh_as", lambda token, *a: calls.append((token, a)) or ""):
            self.assertEqual(request_review(REPO, 42, "eng-qa", "a,b", "app-token"), "team `eng-qa`")
        self.assertEqual(calls, [("app-token", ("api", "-X", "POST", f"repos/{REPO}/pulls/42/requested_reviewers", "-f", "team_reviewers[]=eng-qa"))])

    def test_named_people_are_asked_when_the_team_cannot_be(self):
        calls = []

        def refuse(token, *a):
            raise RuntimeError("Resource not accessible by integration")
        with mock.patch.object(verify_fix, "gh_as", refuse), mock.patch.object(verify_fix, "gh", lambda *a: calls.append(a) or ""), \
                mock.patch.object(verify_fix.time, "sleep", lambda s: self.fail("no wait")):
            self.assertEqual(request_review(REPO, 42, "eng-qa", "anvesh-loft, adriankabala", "app-token"), "anvesh-loft, adriankabala")
        self.assertEqual(calls[0][:2], ("api", f"repos/{REPO}/pulls/42"), "the PR is read first: the code owners may have asked the team already")
        self.assertEqual(calls[1][-4:], ("-f", "reviewers[]=anvesh-loft", "-f", "reviewers[]=adriankabala"))

    def test_a_team_request_the_app_token_sees_or_the_bot_s_own_flip_made_counts(self):
        calls, app_reads = [], ["eng-qa\n"]

        def app(token, *a):
            calls.append(("app",) + a)
            if a[1] == "-X":
                raise RuntimeError("gh api -X POST failed: gh: Validation Failed (HTTP 422)")
            return app_reads.pop(0) if app_reads else ""
        with mock.patch.object(verify_fix, "gh_as", app), mock.patch.object(verify_fix, "gh", lambda *a: calls.append(a) or ""):
            self.assertEqual(request_review(REPO, 42, "eng-qa", "anvesh-loft", "app-token"), "team `eng-qa`")
            self.assertEqual([c[:3] for c in calls], [("app", "api", "-X"), ("app", "api", f"repos/{REPO}/pulls/42")], "the app token sees the team: nobody else is asked")
            calls.clear()
            self.assertEqual(request_review(REPO, 42, "eng-qa", "anvesh-loft", "app-token", flipped=True), "team `eng-qa`")
            self.assertEqual([c[:3] for c in calls], [("app", "api", "-X"), ("app", "api", f"repos/{REPO}/pulls/42"), ("api", f"repos/{REPO}/pulls/42", "--jq")],
                             "no token sees the team after the bot's own flip: the code owners asked it at the flip, nobody else is asked")
            calls.clear()
            self.assertEqual(request_review(REPO, 42, "eng-qa", "anvesh-loft", "app-token"), "anvesh-loft", "no flip in this hand-over: the people")
            self.assertEqual(calls[-1][:3], ("api", "-X", "POST"))

    def test_without_a_token_or_names_nobody_is_asked_and_the_comment_mentions_the_team(self):
        with mock.patch.object(verify_fix, "gh", lambda *a: self.fail("no call expected")):
            self.assertEqual(request_review(REPO, 42, "eng-qa", "", ""), "")
        text = comment_text(result([run(1), run(2), run(3)], [check()]), "", "eng-qa", False)
        self.assertIn("@loft-sh/eng-qa please review", text)
        self.assertIn("### ✅ Verified, ready for review\n\n- ✅ [Run 1](https://x/runs/101) · 5 of 5 passed\n- ✅ [Run 2](https://x/runs/102) · 5 of 5 passed\n"
                      "- ✅ [Run 3](https://x/runs/103) · 5 of 5 passed\n- ✅ PR checks · 1 of 1 green\n\nMarked ready for review. @loft-sh/eng-qa please review.", text)


class CommentTest(unittest.TestCase):
    def test_a_failed_round_says_the_agent_revises_and_the_last_round_asks_for_a_person(self):
        failed = result([run(1, failed={"Deletion blocks": "boom"}, targets={"Deletion blocks": "failed"})], [check()], filter="feature: containsAny deletion")
        text = comment_text(failed, "", "eng-qa", False)
        self.assertTrue(text.startswith("### 🔄 Round 1 failed, the fixer will revise\n\n- ❌ [Run 1](https://x/runs/101) · 5 of 6 passed, failed: `Deletion blocks`"), text)
        self.assertIn("**Why**\n- The fixed spec did not pass in [run 1](https://x/runs/101): `Deletion blocks` failed\n\n**Next** · the fixer looks at the failure and runs round 2 of 3.", text)
        last = comment_text(dict(failed, round=3), "", "eng-qa", True)
        self.assertIn("### 🙋 Needs a person: round 3 failed and 3 rounds is the limit", last)
        self.assertIn("**What you can do**\n- [Re-run the verification](https://github.com/loft-sh/loft-enterprise/actions/workflows/flake-autopilot-verify.yaml) "
                      "with PR 42, round 4, label `feature: containsAny deletion`", last)
        self.assertNotIn("mark this PR ready", last, "the fixed spec failed: not a case for marking it ready")
        blocked = result([run(1, note="no report")], [check()])
        text = comment_text(blocked, "", "eng-qa", False)
        self.assertIn("### 🙋 Needs a person: the verification could not finish", text)
        self.assertIn("- ⚠️ [Run 1](https://x/runs/101) · 5 of 5 passed (no report)", text)
        self.assertIn("**Why**\n- No result from [run 1](https://x/runs/101) (no report)", text)
        elsewhere = result([run(1), run(2), run(3, failed={"Fleet bounds": "403"}, passed=57)], [check()], round_no=3)
        text = comment_text(elsewhere, "", "eng-qa", True)
        self.assertIn("- A spec this PR does not touch failed in [run 3](https://x/runs/103): `Fleet bounds`\n- The fixed spec passed in all 3 runs", text)
        self.assertIn("- Or mark this PR ready for review if you agree the failure is not in this fix", text)
        self.assertIn("- ❌ [Run 3](https://x/runs/103) · 57 of 58 passed, failed: `Fleet bounds`", text, "not ⚠️: only a ready round takes that run as green")
        waiting = result([run(1), run(2), run(3)], [check(), check(name="e2e", status="in_progress", conclusion=None, run_id=8)])
        self.assertIn("- ⏳ PR checks · 1 of 2 green, still running: [e2e](" + URL.format(run=8, job=1) + ")", "\n".join(verify_fix.round_lines(waiting)))
        self.assertIn("- ⚠️ PR checks · none found", "\n".join(verify_fix.round_lines(result([run(1)], []))))


class RunsAndChecksTest(unittest.TestCase):
    def test_three_whole_feature_runs_are_dispatched_on_the_pr_branch_at_its_head(self):
        dispatched = []
        report = [{"SuiteDescription": "S", "SuiteSucceeded": True, "SpecReports": [
            {"LeafNodeType": "It", "State": "passed", "LeafNodeText": "a", "ContainerHierarchyTexts": ["Deletion"]}]}]
        with mock.patch.object(verify_fix, "dispatch", lambda *a, **k: dispatched.append((a, k))), \
                mock.patch.object(verify_fix, "find_runs", lambda repo, markers, since, deadline: {n: 100 + n for n in markers}), \
                mock.patch.object(verify_fix, "wait_runs", lambda repo, ids, since, deadline: {n: {"id": rid, "status": "completed", "conclusion": "success", "html_url": f"https://x/runs/{rid}"} for n, rid in ids.items()}), \
                mock.patch.object(verify_fix, "download_report", lambda repo, rid: report):
            runs = feature_runs(REPO, PR, "feature: containsAny deletion", 3, 2, 10)
        self.assertEqual(len(dispatched), 3)
        for i, (args, kwargs) in enumerate(dispatched, 1):
            repo, ref, group, head_sha, marker = args
            self.assertEqual((ref, group["filter"], head_sha, marker, kwargs), ("main", "feature: containsAny deletion", PR["sha"], f"flake-autopilot-verify-42-r2-{i}", {"focus": "", "platform_image": ""}),
                             "the workflow file comes from main, never from a branch the bot can push to; head-sha pins the code under test")
        self.assertEqual([(r["n"], r["id"], r["passed"], r["failed"], r["note"]) for r in runs], [(1, 101, 1, {}, ""), (2, 102, 1, {}, ""), (3, 103, 1, {}, "")])

    def test_the_feature_runs_test_the_platform_build_the_nightly_tested(self):
        digest = "ghcr.io/loft-sh/vcluster-platform@sha256:" + "c" * 64
        asked, dispatched = [], []
        body = "Opened by the flake fixer bot after nightly run [42538087111](https://github.com/loft-sh/loft-enterprise/actions/runs/42538087111).\n\n## Spec\n`a`"
        with mock.patch.object(verify_fix, "download_platform_image", lambda repo, run_id: asked.append((repo, run_id)) or digest):
            self.assertEqual(verify_fix.nightly_platform_image(REPO, body), digest)
            self.assertEqual(verify_fix.nightly_platform_image(REPO, "no run named"), "")
        self.assertEqual(asked, [(REPO, 42538087111)], "the nightly the PR body names, read once")
        with mock.patch.object(verify_fix, "download_platform_image", side_effect=RuntimeError("gh api failed")), mock.patch("sys.stderr"):
            self.assertEqual(verify_fix.nightly_platform_image(REPO, body), "", "a failed read is a warning: the digest is a wish for the runs, not a condition of the verification")
        with mock.patch.object(verify_fix, "dispatch", lambda *a, **k: dispatched.append(k.get("platform_image"))), \
                mock.patch.object(verify_fix, "find_runs", lambda repo, markers, since, deadline: {n: 100 + n for n in markers}), \
                mock.patch.object(verify_fix, "wait_runs", lambda repo, ids, since, deadline: {n: {"id": rid, "status": "completed", "conclusion": "success", "html_url": f"https://x/runs/{rid}"} for n, rid in ids.items()}), \
                mock.patch.object(verify_fix, "download_report", lambda repo, rid: []):
            feature_runs(REPO, dict(PR, platform_image=digest), "feature: containsAny deletion", 2, 1, 10)
        self.assertEqual(dispatched, [digest, digest], "every whole-feature run of the fix installs the build the nightly failed on")

    def test_a_second_attempt_dispatches_only_the_named_runs_under_the_again_marker(self):
        dispatched = []
        report = [{"SuiteDescription": "S", "SuiteSucceeded": True, "SpecReports": [
            {"LeafNodeType": "It", "State": "passed", "LeafNodeText": "a", "ContainerHierarchyTexts": ["Deletion"]}]}]
        with mock.patch.object(verify_fix, "dispatch", lambda *a, **k: dispatched.append(a[4])), \
                mock.patch.object(verify_fix, "find_runs", lambda repo, markers, since, deadline: {n: 200 + n for n in markers}), \
                mock.patch.object(verify_fix, "wait_runs", lambda repo, ids, since, deadline: {n: {"id": rid, "status": "completed", "conclusion": "success", "html_url": f"https://x/runs/{rid}"} for n, rid in ids.items()}), \
                mock.patch.object(verify_fix, "download_report", lambda repo, rid: report):
            runs = feature_runs(REPO, PR, "f", [3], 1, 10, targets=["Deletion a"], again=True)
        self.assertEqual(dispatched, ["flake-autopilot-verify-42-r1-3-again"])
        self.assertEqual([(r["n"], r["id"], r["passed"]) for r in runs], [(3, 203, 1)])

    def test_a_spec_nested_in_several_containers_gets_the_describe_and_the_it_text_as_its_short_name(self):
        report = [{"SuiteDescription": "S", "SuiteSucceeded": False, "SpecReports": [
            {"LeafNodeType": "It", "State": "passed", "LeafNodeText": "a", "ContainerHierarchyTexts": ["Deletion"]},
            {"LeafNodeType": "It", "State": "failed", "LeafNodeText": "bounds a tenant", "ContainerHierarchyTexts": ["Fleet", "Grafana", "metrics"], "Failure": {"Message": "403"}}]}]
        with mock.patch.object(verify_fix, "dispatch", lambda *a, **k: None), \
                mock.patch.object(verify_fix, "find_runs", lambda repo, markers, since, deadline: {n: 100 + n for n in markers}), \
                mock.patch.object(verify_fix, "wait_runs", lambda repo, ids, since, deadline: {n: {"id": rid, "status": "completed", "conclusion": "failure", "html_url": f"https://x/runs/{rid}"} for n, rid in ids.items()}), \
                mock.patch.object(verify_fix, "download_report", lambda repo, rid: report):
            (r,) = feature_runs(REPO, PR, "f", 1, 1, 1, targets=["Deletion a"])
        self.assertEqual(r["short"], {"Fleet Grafana metrics bounds a tenant": "Fleet · bounds a tenant", "Deletion a": "Deletion a"})
        self.assertIn("failed: `Fleet · bounds a tenant`", verify_fix.run_line(r))
        self.assertEqual(verify_fix.why_lines(result([r], [check()]), links=False), ["A spec this PR does not touch failed in run 1: `Fleet · bounds a tenant`", "The fixed spec passed"])

    def test_the_runs_report_the_state_of_the_pr_s_own_specs(self):
        report = [{"SuiteDescription": "S", "SuiteSucceeded": True, "SpecReports": [
            {"LeafNodeType": "It", "State": "passed", "LeafNodeText": "a", "ContainerHierarchyTexts": ["Deletion"]},
            {"LeafNodeType": "It", "State": "skipped", "LeafNodeText": "b", "ContainerHierarchyTexts": ["Deletion"]}]}]
        with mock.patch.object(verify_fix, "dispatch", lambda *a, **k: None), \
                mock.patch.object(verify_fix, "find_runs", lambda repo, markers, since, deadline: {n: 100 + n for n in markers}), \
                mock.patch.object(verify_fix, "wait_runs", lambda repo, ids, since, deadline: {n: {"id": rid, "status": "completed", "conclusion": "success", "html_url": ""} for n, rid in ids.items()}), \
                mock.patch.object(verify_fix, "download_report", lambda repo, rid: report):
            ran = feature_runs(REPO, PR, "f", 1, 1, 1, targets=["Deletion a"])
            skipped = feature_runs(REPO, PR, "f", 1, 1, 1, targets=["Deletion b"])
            absent = feature_runs(REPO, PR, "f", 1, 1, 1, targets=["Deletion c"])
        self.assertEqual((ran[0]["targets"], ran[0]["note"], verdict_of(ran, [check()])), ({"Deletion a": "passed"}, "", "ready"))
        self.assertEqual((skipped[0]["targets"], skipped[0]["note"]), ({"Deletion b": "skipped"}, "the fixed spec did not run: `Deletion b` skipped"))
        self.assertEqual((absent[0]["targets"], verdict_of(absent, [check()])), ({"Deletion c": "not run"}, "blocked"))
        self.assertIn("fixed spec `Deletion b` skipped", "\n".join(verify_fix.round_lines(result(skipped, [check()]))))

    def test_a_run_that_was_never_found_or_failed_before_the_specs_is_told_apart(self):
        with mock.patch.object(verify_fix, "dispatch", lambda *a, **k: None), \
                mock.patch.object(verify_fix, "find_runs", lambda repo, markers, since, deadline: {1: 101, 2: None, 3: 103}), \
                mock.patch.object(verify_fix, "wait_runs", lambda repo, ids, since, deadline: {
                    1: {"id": 101, "status": "timeout", "conclusion": None, "html_url": ""},
                    3: {"id": 103, "status": "completed", "conclusion": "failure", "html_url": ""}}), \
                mock.patch.object(verify_fix, "download_report", lambda repo, rid: None):
            runs = feature_runs(REPO, PR, "f", 3, 1, 1)
        self.assertEqual([(r["n"], r["status"], r["note"]) for r in runs],
                         [(1, "timeout", "timeout"), (2, None, "not found"), (3, "completed", BUILD_FAILED_NOTE)])

    def test_pr_checks_leave_out_the_feature_runs_keep_the_ids_and_wait_until_none_is_running(self):
        unit, feature = URL.format(run=7, job=1), URL.format(run=101, job=2)
        pages = [{"check_runs": [{"id": 71, "name": "unit", "status": "in_progress", "conclusion": None, "html_url": unit},
                                 {"id": 1012, "name": "feature", "status": "completed", "conclusion": "success", "html_url": feature}]},
                 {"check_runs": [{"id": 71, "name": "unit", "status": "completed", "conclusion": "success", "html_url": unit},
                                 {"id": 1012, "name": "feature", "status": "completed", "conclusion": "success", "html_url": feature}]}]
        with mock.patch.object(verify_fix, "gh_api", lambda path: pages.pop(0)), mock.patch.object(verify_fix.time, "sleep", lambda s: None):
            checks = pr_checks(REPO, "abc", {101}, verify_fix.time.time() + 600)
        self.assertEqual(checks, [{"id": 71, "name": "unit", "status": "completed", "conclusion": "success", "url": unit, "run_id": 7, "job_id": 1}])
        self.assertEqual(pages, [])

    def test_pr_checks_read_every_page_so_a_red_gate_past_the_first_hundred_counts(self):
        first = [{"id": i, "name": f"check {i}", "status": "completed", "conclusion": "success", "html_url": URL.format(run=i, job=1)} for i in range(1, 101)]
        second = [{"id": 200, "name": "late gate", "status": "completed", "conclusion": "failure", "html_url": URL.format(run=200, job=1)}]
        pages = {"page=1": {"check_runs": first}, "page=2": {"check_runs": second}}
        with mock.patch.object(verify_fix, "gh_api", lambda path: pages[path.rsplit("&", 1)[1]]):
            checks = pr_checks(REPO, "abc", set(), verify_fix.time.time() + 600)
        self.assertEqual(len(checks), 101)
        self.assertEqual([c["name"] for c in checks if c["conclusion"] == "failure"], ["late gate"])

    def test_pr_checks_stop_at_the_deadline_with_the_pending_check_as_it_is(self):
        page = {"check_runs": [{"id": 81, "name": "e2e", "status": "queued", "conclusion": None, "html_url": URL.format(run=8, job=1)}]}
        with mock.patch.object(verify_fix, "gh_api", lambda path: page):
            checks = pr_checks(REPO, "abc", set(), verify_fix.time.time() - 1)
        self.assertEqual(checks[0]["status"], "queued")

    def test_check_failures_name_the_failed_specs_of_an_e2e_run_and_the_annotations_of_any_other_check(self):
        def api(path):
            if path.endswith("/check-runs/91/annotations?per_page=20"):
                return [{"message": "flake-lint: e2e/x.go: a fixed delay added, see password=hunter2"}, {"message": 'password: "' + "x" * 400 + '"'}]
            return {"path": ".github/workflows/e2e-ginkgo.yaml" if path.endswith("/runs/8") else ".github/workflows/unit-tests.yaml"}
        report = [{"SuiteDescription": "S", "SuiteSucceeded": False, "SpecReports": [
            {"LeafNodeType": "It", "State": "failed", "LeafNodeText": "blocks", "ContainerHierarchyTexts": ["Deletion"], "Failure": {"Message": "password=hunter2 leaked"}}]}]
        checks = [check("e2e (1)", conclusion="failure", run_id=8), check("e2e (2)", conclusion="failure", run_id=8, job_id=2),
                  check("Flake lint", conclusion="failure", run_id=9), check("ok", run_id=10)]
        with mock.patch.object(verify_fix, "gh_api", api), mock.patch.object(verify_fix, "download_report", lambda repo, rid: report):
            failures = check_failures(REPO, checks)
        self.assertEqual([(f["name"], f["run_id"], f["job_id"], list(f["failed"]), f["annotations"]) for f in failures],
                         [("e2e (1)", 8, 1, ["Deletion blocks"], []), ("Flake lint", 9, 1, [], ["flake-lint: e2e/x.go: a fixed delay added, see password=[redacted]", 'password: "[redacted]"'])],
                         "an annotation is redacted before it is cut, so a long password is not split by the cut")
        self.assertEqual(failures[0]["failed"]["Deletion blocks"], "password=[redacted] leaked", "the message is redacted when the report is parsed")


class SkipTest(unittest.TestCase):
    def test_only_an_open_draft_of_this_repository_on_a_bot_branch_is_verified(self):
        self.assertIsNone(skip_reason(REPO, PR))
        self.assertEqual(skip_reason(REPO, dict(PR, state="closed")), "PR #42 is closed")
        self.assertEqual(skip_reason(REPO, dict(PR, head_repo="someone/loft-enterprise")), "PR #42 comes from another repository")
        self.assertEqual(skip_reason(REPO, dict(PR, draft=False)), "PR #42 is already out of draft")
        self.assertEqual(skip_reason(REPO, dict(PR, branch="feature/x")), "PR #42 is not on a `flake-fixer/` branch")
        self.assertEqual(skip_reason(REPO, dict(PR, author="anvesh-loft")), "PR #42 is by anvesh-loft, not the bot", "a person's PR on the bot's prefix is not verified")
        self.assertEqual(skip_reason(REPO, dict(PR, author="vcluster-qa-bot-fan")), "PR #42 is by vcluster-qa-bot-fan, not the bot", "a login that contains the app name is not the app")
        self.assertIsNone(skip_reason(REPO, dict(PR, author="app/vcluster-qa-bot")), "the login as gh pr view spells it")
        self.assertEqual(skip_reason(REPO, dict(PR, author="vcluster-qa-bot")), "PR #42 is by vcluster-qa-bot, not the bot", "the bare name is a different GitHub login")


class VerifyMainTest(unittest.TestCase):
    def main_with(self, runs, checks, round_no=1, pr=PR, files=("e2e/test_deletion.go",), files_raise=None, lint_result=(True, ["flake-lint: clean"]), pr_later=None, runs_raise=None, label_filter="feature: containsAny deletion", checks_later=None, rerun=(), extra=(), runs_again=None, first_took=0):
        calls, d, clock = [], tempfile.mkdtemp(), [verify_fix.time.time()]
        prs = [pr, pr_later or pr]
        check_pages = [checks, checks if checks_later is None else checks_later]
        self.deadlines, self.owns, self.again_waits = [], [], []

        def pr_checks(repo, sha, own, deadline):
            self.deadlines.append(deadline)
            self.owns.append(set(own))
            return check_pages.pop(0)

        def feature_runs(*a, **k):
            if k.get("again"):
                self.again_waits.append(a[5])
            else:
                clock[0] += first_took
            calls.append(("feature_runs", a[3], True) if k.get("again") else ("feature_runs",))
            if runs_raise:
                raise runs_raise
            return runs_again or [] if k.get("again") else runs

        def rerun_red_checks(repo, c, deadline):
            calls.append(("rerun", verify_fix.red_runs(c)))
            return list(rerun)
        argv = ["verify_fix.py", "--pr", "42", "--round", str(round_no), "--filter", label_filter,
                "--out", os.path.join(d, "verify.json"), "--summary", os.path.join(d, "summary.md"), "--github-output", os.path.join(d, "out"), *extra]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(verify_fix.time, "sleep", lambda s: None), \
                mock.patch.object(verify_fix.time, "time", (lambda: clock[0]) if first_took else verify_fix.time.time), \
                mock.patch.object(verify_fix, "pull_request", lambda repo, n: prs.pop(0)), \
                mock.patch.object(verify_fix, "pr_files", lambda repo, n: list(files) if files_raise is None else (_ for _ in ()).throw(files_raise)), \
                mock.patch.object(verify_fix, "lint", lambda repo, n, script: lint_result), \
                mock.patch.object(verify_fix, "feature_runs", feature_runs), \
                mock.patch.object(verify_fix, "pr_checks", pr_checks), \
                mock.patch.object(verify_fix, "rerun_red_checks", rerun_red_checks), \
                mock.patch.object(verify_fix, "check_failures", lambda repo, c: []), \
                mock.patch.object(verify_fix, "gh", lambda *a: calls.append(a) or ""), \
                mock.patch.object(verify_fix, "gh_with_body", lambda text, *a: calls.append(a + (text,)) or (COMMENT_URL + "\n" if a[:2] == ("pr", "comment") else "")):
            try:
                code = verify_fix.main()
            except Exception as e:  # noqa: BLE001 - a crash after the dispatch is a case under test
                code = type(e).__name__
        with open(os.path.join(d, "verify.json")) as f:
            saved = json.load(f)
        with open(os.path.join(d, "out")) as f:
            out = f.read()
        return code, calls, saved, out

    def test_a_body_that_names_no_spec_blocks_before_any_cluster(self):
        code, calls, saved, _ = self.main_with([], [], pr=dict(PR, body="Opened by the flake fixer bot.\n\n## Spec\n\nx\n"))
        self.assertEqual((code, saved["verdict"], saved["reason"]), (1, "blocked", verify_fix.NO_SPEC))
        self.assertEqual([c[:2] for c in calls], [("pr", "edit"), ("pr", "comment")], "no feature run was dispatched")

    def test_the_verifiers_reads_survive_one_server_error_each(self):
        """The PR, its file list and the lint diff are read through rerun_specs.gh, so a first 502 on any of them is tried again."""
        import collect_nightly
        import rerun_specs
        seen, slept = {}, []
        pr_json = {"html_url": f"https://github.com/{REPO}/pull/42", "head": {"ref": "flake-fixer/x", "sha": "abc", "repo": {"full_name": REPO}}, "base": {"sha": "base"},
                   "user": {"login": "vcluster-qa-bot[bot]"}, "state": "open", "draft": True, "body": ""}

        def run(cmd, **kw):
            if cmd[0] == "bash":
                return subprocess.CompletedProcess(cmd, 0, stdout="flake-lint: clean\n", stderr="")
            kind = "diff" if cmd[1] == "pr" else ("files" if "/files?" in cmd[2] else "pull")
            seen[kind] = seen.get(kind, 0) + 1
            if seen[kind] == 1:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 502 Bad Gateway")
            body = {"pull": json.dumps(pr_json), "files": json.dumps([{"filename": "e2e/test_deletion.go", "status": "modified"}]), "diff": "diff --git a/e2e/x b/e2e/x\n"}[kind]
            return subprocess.CompletedProcess(cmd, 0, stdout=body, stderr="")
        with mock.patch.object(rerun_specs.subprocess, "run", side_effect=run), mock.patch.object(collect_nightly, "RETRY_SLEEP", slept.append):
            pr = verify_fix.pull_request(REPO, 42)
            files = verify_fix.pr_files(REPO, 42)
            lint = verify_fix.lint(REPO, 42, "lint.sh")
        self.assertEqual((pr["author"], pr["branch"]), ("vcluster-qa-bot[bot]", "flake-fixer/x"))
        self.assertIn("e2e/test_deletion.go", json.dumps(files))
        self.assertEqual(lint, (True, ["flake-lint: clean"]))
        self.assertEqual((seen, slept), ({"pull": 2, "files": 2, "diff": 2}, [2, 2, 2]), "each read failed once and was asked again")

    def test_a_crash_before_the_dispatch_tells_the_pr_as_well(self):
        """A brief GitHub error while reading the PR's files used to leave a silent draft: no status line, no comment."""
        code, calls, saved, _ = self.main_with([], [], files_raise=RuntimeError("gh api failed: HTTP 502"))
        self.assertEqual((code, saved["verdict"], saved["files"], saved["lint"]), ("RuntimeError", "blocked", [], []))
        self.assertIn("the verification crashed: gh api failed: HTTP 502", saved["reason"])
        self.assertEqual([c[:2] for c in calls], [("pr", "edit"), ("pr", "comment")], "the PR hears of it, nothing was dispatched")

    def test_a_crash_after_the_dispatch_tells_the_pr_and_still_fails_the_job(self):
        code, calls, saved, _ = self.main_with([], [], runs_raise=RuntimeError("gh api failed: password=hunter2"))
        self.assertEqual((code, saved["verdict"]), ("RuntimeError", "blocked"))
        self.assertIn("the verification crashed: gh api failed: password=[redacted]", saved["reason"])
        self.assertIn("flake-autopilot-verify-42-r1-1 to -3", saved["reason"], "a person can find the dispatched runs by name")
        self.assertEqual([c[:2] for c in calls], [("feature_runs",), ("pr", "edit"), ("pr", "comment")])

    def test_an_unlabeled_group_blocks_with_a_comment_instead_of_a_silent_draft(self):
        code, calls, saved, _ = self.main_with([], [], label_filter="")
        self.assertEqual((code, saved["verdict"], saved["reason"]), (1, "blocked", verify_fix.NO_FILTER))
        self.assertEqual([c[:2] for c in calls], [("pr", "edit"), ("pr", "comment")], "nothing was dispatched")

    def test_ready_records_the_round_in_the_body_and_leaves_the_hand_over_to_the_next_step(self):
        code, calls, saved, out = self.main_with([run(1), run(2), run(3)], [check()])
        self.assertEqual((code, saved["verdict"], saved["base_sha"], saved["author"]), (0, "ready", "base000", "vcluster-qa-bot[bot]"))
        self.assertIn("verdict<<", out)
        self.assertEqual([c[:2] for c in calls], [("feature_runs",), ("pr", "edit")])
        self.assertIn("## Verification", calls[-1][-1])
        self.assertIn("> ✅ **Status:** verified in round 1, being handed over for review.", calls[-1][-1], "not 'ready for review' before the hand-over ran")
        self.assertIn("- ✅ Flake lint · clean", calls[-1][-1])
        self.assertNotIn("comment_url", saved)

    def test_a_red_check_beside_green_feature_runs_is_re_run_once_and_ready_when_it_turns_green(self):
        code, calls, saved, _ = self.main_with([run(1), run(2), run(3)], [check(conclusion="failure", run_id=7)], checks_later=[check(run_id=7)], rerun=[7])
        self.assertEqual((code, saved["verdict"], saved["checks_rerun"]), (0, "ready", [7]))
        self.assertEqual([c[:2] for c in calls], [("feature_runs",), ("rerun", [7]), ("pr", "edit")])
        self.assertIn("PR checks re-run once: [7](https://github.com/loft-sh/loft-enterprise/actions/runs/7)", calls[-1][-1])

    def test_a_red_check_that_stays_red_after_the_re_run_goes_to_the_agent(self):
        code, calls, saved, _ = self.main_with([run(1), run(2), run(3)], [check(conclusion="failure", run_id=7)], checks_later=[check(conclusion="failure", run_id=7)], rerun=[7])
        self.assertEqual((code, saved["verdict"], saved["checks_rerun"]), (0, "failed", [7]))
        self.assertEqual([c[:2] for c in calls], [("feature_runs",), ("rerun", [7]), ("pr", "edit"), ("pr", "comment")])
        self.assertIn("re-run once: [7](", calls[-1][-1])
        self.assertIn("the fixer will revise", calls[-1][-1])

    def test_the_re_run_needs_twenty_minutes_of_budget_and_its_wait_ends_at_the_budget(self):
        _, calls, saved, _ = self.main_with([run(1), run(2), run(3)], [check(conclusion="failure", run_id=7)], checks_later=[check(run_id=7)], rerun=[7], extra=("--total-min", "10"))
        self.assertEqual((saved["verdict"], [c[:2] for c in calls]), ("failed", [("feature_runs",), ("pr", "edit"), ("pr", "comment")]), "under 20 minutes left: no re-run")
        start = verify_fix.time.time()
        _, calls, saved, _ = self.main_with([run(1), run(2), run(3)], [check(conclusion="failure", run_id=7)], checks_later=[check(run_id=7)], rerun=[7], extra=("--total-min", "25"))
        self.assertEqual((saved["verdict"], saved["checks_rerun"]), ("ready", [7]))
        self.assertGreater(self.deadlines[0], start + 100 * 60, "the first wait keeps its 120 minutes")
        self.assertLessEqual(self.deadlines[1], start + 25 * 60 + 5, "the second wait ends at the budget, not 120 minutes later")

    def test_the_off_switch_sends_a_red_check_to_the_agent_without_a_re_run(self):
        code, calls, saved, _ = self.main_with([run(1), run(2), run(3)], [check(conclusion="failure", run_id=7)], rerun=[7], extra=("--rerun-checks", "0"))
        self.assertEqual((code, saved["verdict"]), (0, "failed"))
        self.assertNotIn("checks_rerun", saved)
        self.assertEqual([c[:2] for c in calls], [("feature_runs",), ("pr", "edit"), ("pr", "comment")])

    def test_a_failed_feature_run_is_the_agent_s_and_no_check_is_re_run(self):
        code, calls, saved, _ = self.main_with([run(1, failed={"Deletion blocks": "boom"}), run(2), run(3)], [check(conclusion="failure", run_id=7)], rerun=[7])
        self.assertEqual((code, saved["verdict"]), (0, "failed"))
        self.assertNotIn("checks_rerun", saved)
        self.assertEqual([c[:2] for c in calls], [("feature_runs",), ("pr", "edit"), ("pr", "comment")])

    def test_a_lint_failure_costs_no_cluster_and_goes_back_to_the_agent(self):
        code, calls, saved, _ = self.main_with([], [], lint_result=(False, ["::error::flake-lint: e2e/x.go: a fixed delay added"]))
        self.assertEqual((code, saved["verdict"], saved["lint"]), (0, "failed", ["::error::flake-lint: e2e/x.go: a fixed delay added"]))
        self.assertEqual((saved["targets"], saved["specs"]), (["Deletion blocks"], [{"full_name": "Deletion blocks", "file": "e2e/x.go", "line": 1}]),
                         "no run happened, and the revision's lookup still knows the PR's specs")
        self.assertEqual([c[:2] for c in calls], [("pr", "edit"), ("pr", "comment")])
        self.assertIn("- ❌ Flake lint · flake-lint: e2e/x.go: a fixed delay added", calls[-1][-1])
        self.assertIn("the fixer will revise", calls[-1][-1])

    def test_a_file_outside_e2e_blocks_before_anything_runs(self):
        code, calls, saved, _ = self.main_with([], [], files=("e2e/x.go", ".github/scripts/flake-autopilot/agent_result.py"))
        self.assertEqual((code, saved["verdict"]), (1, "blocked"))
        self.assertEqual([c[:2] for c in calls], [("pr", "edit"), ("pr", "comment")])
        self.assertIn("files outside `e2e/`: `.github/scripts/flake-autopilot/agent_result.py`", calls[-1][-1])

    def test_the_test_roots_decide_which_files_are_outside(self):
        with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_TEST_ROOTS": "e2e/,staging/github.com/loft-sh/vcluster/e2e/"}):
            code, calls, saved, _ = self.main_with([], [], files=("e2e/x.go", "staging/github.com/loft-sh/vcluster/e2e/y.go", "vendor/github.com/loft-sh/vcluster/e2e/z.go"))
        self.assertEqual((code, saved["verdict"]), (1, "blocked"))
        self.assertIn("files outside `e2e/` or `staging/github.com/loft-sh/vcluster/e2e/`: `vendor/github.com/loft-sh/vcluster/e2e/z.go`", calls[-1][-1],
                      "the staged OSS test is inside the vcluster-pro roots, the vendor symlink is not")

    def test_failed_before_the_last_round_exits_zero_and_in_the_last_round_or_blocked_exits_one(self):
        code, calls, saved, _ = self.main_with([run(1, failed={"Deletion blocks": "boom"}), run(2), run(3)], [check()])
        self.assertEqual((code, saved["verdict"]), (0, "failed"))
        self.assertIn("the fixer will revise", calls[-1][-1])
        self.assertIn("> 🔄 **Status:** round 1 failed, the fixer is revising. Draft until the verification passes.", calls[-2][-1], "the body says why it is a draft")
        self.assertEqual(saved["comment_url"], COMMENT_URL, "the Slack reply links the comment gh printed")
        code, calls, saved, _ = self.main_with([run(1, failed={"Deletion blocks": "boom"}, targets={"Deletion blocks": "failed"})], [check()], round_no=3)
        self.assertEqual((code, saved["verdict"]), (1, "failed"))
        self.assertIn("### 🙋 Needs a person: round 3 failed and 3 rounds is the limit", calls[-1][-1])
        self.assertIn("> 🙋 **Status:** draft, needs a person. The fixed spec did not pass in run 1: `Deletion blocks` failed, see the last comment.", calls[-2][-1])
        code, calls, saved, _ = self.main_with([run(1, note="no report")], [check()])
        self.assertEqual((code, saved["verdict"]), (1, "blocked"))
        self.assertIn("> 🙋 **Status:** draft, needs a person. No result from run 1 (no report), see the last comment.", calls[-2][-1])

    def test_a_head_that_moved_during_the_verification_is_blocked_not_ready(self):
        code, calls, saved, _ = self.main_with([run(1), run(2), run(3)], [check()], pr_later=dict(PR, sha="fff999", body="edited meanwhile"))
        self.assertEqual((code, saved["verdict"]), (1, "blocked"))
        self.assertIn("the head moved to fff999", saved["reason"])
        self.assertTrue(calls[1][-1].startswith(STATUS_START) and "\n\nedited meanwhile" in calls[1][-1], "the body written back is the current one, under the status line")

    def test_a_pr_out_of_draft_is_skipped_without_a_call_and_the_thread_hears_it(self):
        code, calls, saved, out = self.main_with([], [], pr=dict(PR, draft=False))
        self.assertEqual((code, saved["verdict"], calls), (0, "skipped", []))
        self.assertEqual(outputs(out), {"verdict": "skipped", "needs-person": "true"}, "the report promised a reply about this PR")
        self.assertEqual((saved["needs_person"], saved["person_reason"]), (True, f"the verification was skipped: {saved['reason']}"))

    def test_the_slack_thread_hears_why_a_person_is_needed_with_the_comment_s_own_words(self):
        code, calls, saved, out = self.main_with([run(1, failed={"Deletion blocks": "boom"}, targets={"Deletion blocks": "failed"})], [check()], round_no=3)
        self.assertEqual((code, saved["verdict"], saved["needs_person"]), (1, "failed", True))
        self.assertEqual(saved["person_why"], ["The fixed spec did not pass in run 1: `Deletion blocks` failed"], "short and without links; the PR comment carries the detail")
        self.assertEqual(saved["person_next"], "look at the PR comment, then re-run the verification")
        self.assertEqual(saved["person_reason"], "The fixed spec did not pass in run 1: `Deletion blocks` failed")
        self.assertIn("Needs a person", calls[-1][-1])
        self.assertEqual(outputs(out), {"verdict": "failed", "needs-person": "true"})
        code, calls, saved, out = self.main_with([run(1, note="no report")], [check()])
        self.assertEqual((saved["verdict"], saved["needs_person"]), ("blocked", True))
        self.assertEqual(saved["person_why"], ["No result from run 1 (no report)"])
        self.assertEqual(outputs(out)["needs-person"], "true")
        _, calls, saved, _ = self.main_with([run(1), run(2), run(3)], [check()], pr_later=dict(PR, sha="fff999", body="edited meanwhile"))
        self.assertEqual(saved["person_why"], ["the head moved to fff999 during the verification", "The fixed spec passed in all 3 runs"], "the round's reason first, then what the fix did")
        self.assertEqual(saved["person_next"], "look at the PR comment, then re-run the verification", "a blocked round never offers to mark the PR ready")
        self.assertNotIn("mark this PR ready", calls[-1][-1])
        r = result([run(1, failed={"Deletion blocks": "boom"}, targets={"Deletion blocks": "failed"}), run(2, status="in_progress", conclusion=None)],
                   [check(conclusion="failure"), check(name="e2e", status="in_progress", conclusion=None, run_id=8)], round_no=3)
        self.assertEqual(verify_fix.person_reason(r), "The fixed spec did not pass in run 1: `Deletion blocks` failed; No result from run 2 (in_progress); PR check `unit` is red; PR check `e2e` was still running")
        self.assertNotIn("](", verify_fix.person_reason(r))
        _, _, saved, out = self.main_with([run(1, failed={"Deletion blocks": "boom"}), run(2), run(3)], [check()])
        self.assertNotIn("needs_person", saved, "a round that will be revised is not a person's job yet")
        self.assertEqual(outputs(out)["needs-person"], "false")
        _, _, saved, out = self.main_with([run(1), run(2), run(3)], [check()])
        self.assertEqual(saved["verdict"], "ready")
        self.assertEqual(outputs(out), {"verdict": "ready", "needs-person": "false"})


    def test_the_run_is_dispatched_again_and_a_green_second_attempt_is_ready(self):
        other = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        code, calls, saved, _ = self.main_with([run(1), run(2), other], [check()], runs_again=[run(3, run_id=203)])
        self.assertEqual((code, saved["verdict"]), (0, "ready"))
        self.assertEqual(calls, [("feature_runs",), ("feature_runs", [3], True), calls[2]], "only run 3 is dispatched again, named -again")
        self.assertEqual(calls[2][:2], ("pr", "edit"))
        self.assertEqual(saved["runs_rerun"], [{"n": 3, "id": 103, "url": "https://x/runs/103", "failed": ["Fleet Grafana bounds"]}])
        self.assertEqual([r["id"] for r in saved["runs"]], [101, 102, 203])
        self.assertNotIn("unrelated", saved)
        self.assertIn("- Run 3 was re-run once: its first attempt [103](https://x/runs/103) failed on `Fleet Grafana bounds`, specs this PR does not touch", calls[-1][-1])

    def test_a_second_failure_on_another_spec_outside_the_fix_still_hands_the_pr_over_with_a_note(self):
        other = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        code, calls, saved, out = self.main_with([run(1), run(2), other], [check()], runs_again=[run(3, failed={"Fleet Grafana scopes": "403"}, passed=57, run_id=203)])
        self.assertEqual((code, saved["verdict"], outputs(out)["verdict"]), (0, "ready", "ready"))
        self.assertEqual(saved["unrelated"], [{"n": 3, "id": 203, "url": "https://x/runs/203", "specs": ["Fleet Grafana scopes"], "first_specs": ["Fleet Grafana bounds"]}])
        self.assertEqual([c[:2] for c in calls], [("feature_runs",), ("feature_runs", [3]), ("pr", "edit")], "no comment here: the hand-over step comments")
        self.assertIn("> ✅ **Status:** verified in round 1, being handed over for review. ⚠️ One run failed on specs outside this fix, see the last comment.", calls[-1][-1])

    def test_the_same_spec_failing_in_both_attempts_counts_against_the_fix(self):
        other = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        code, calls, saved, out = self.main_with([run(1), run(2), other], [check()], runs_again=[run(3, failed={"Fleet Grafana bounds": "403"}, passed=57, run_id=203)])
        self.assertEqual((code, saved["verdict"], outputs(out)["verdict"]), (0, "failed", "failed"), "a spec that fails every time at the head is not a flake elsewhere: the fixer looks")
        self.assertEqual((saved["runs"][2]["id"], saved["runs"][2]["twice"], saved["runs_rerun"][0]["twice"]), (203, ["Fleet Grafana bounds"], ["Fleet Grafana bounds"]))
        self.assertNotIn("unrelated", saved)
        self.assertEqual([c[:2] for c in calls], [("feature_runs",), ("feature_runs", [3]), ("pr", "edit"), ("pr", "comment")])
        comment = calls[-1][-1]
        self.assertIn("### 🔄 Round 1 failed, the fixer will revise", comment)
        self.assertIn("- ❌ [Run 3](https://x/runs/203) · 57 of 58 passed, failed: `Fleet Grafana bounds`", comment)
        self.assertIn("- Run 3 was re-run once: its first attempt [103](https://x/runs/103) failed on `Fleet Grafana bounds` as well, so it is not taken as a flake elsewhere", comment)
        self.assertIn("- `Fleet Grafana bounds` failed in both attempts of [run 3](https://x/runs/203), so this change may have broken it", comment)
        self.assertNotIn("A spec this PR does not touch", comment)
        self.assertNotIn("mark this PR ready", verify_fix.comment_text(dict(saved, round=3), "", "eng-qa", True), "never offered for a spec that failed every time")

    def test_a_failed_last_round_whose_fix_is_fine_offers_to_mark_the_pr_ready(self):
        other = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        code, calls, saved, _ = self.main_with([run(1), run(2), other], [check()], round_no=3, extra=("--rerun-checks", "0"))
        self.assertEqual((code, saved["verdict"], saved["needs_person"]), (1, "failed", True))
        self.assertEqual(saved["person_next"], "re-run the verification, or mark it ready if the failure is not in this fix")
        self.assertIn("- Or mark this PR ready for review if you agree the failure is not in this fix", calls[-1][-1])

    def test_a_second_attempt_that_fails_the_fixed_spec_goes_to_the_agent(self):
        other = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        again = run(3, failed={"Deletion blocks": "boom"}, targets={"Deletion blocks": "failed"}, run_id=203)
        code, calls, saved, _ = self.main_with([run(1), run(2), other], [check()], runs_again=[again])
        self.assertEqual((code, saved["verdict"]), (0, "failed"))
        self.assertEqual([c[:2] for c in calls], [("feature_runs",), ("feature_runs", [3]), ("pr", "edit"), ("pr", "comment")])
        self.assertIn("The fixed spec did not pass in [run 3](https://x/runs/203): `Deletion blocks` failed", calls[-1][-1])

    def test_a_lost_run_is_dispatched_again_and_a_green_second_attempt_is_ready(self):
        lost = lost_run()
        code, calls, saved, _ = self.main_with([run(1), run(2), lost], [check()], runs_again=[run(3, run_id=203)])
        self.assertEqual((code, saved["verdict"]), (0, "ready"), "#9652 round 1: a setup failure in run 3 cost a revise round and a person")
        self.assertEqual(calls[:2], [("feature_runs",), ("feature_runs", [3], True)])
        self.assertEqual(saved["runs_rerun"], [{"n": 3, "id": 103, "url": "https://x/runs/103", "failed": ["Deletion deploys"], "lost": True, "targets": {"Deletion blocks": "skipped"}, "setup": "on `Deletion deploys`"}])
        self.assertEqual([r["id"] for r in saved["runs"]], [101, 102, 203])
        self.assertIn("- Run 3 was re-run once: its first attempt [103](https://x/runs/103) failed in setup before the fixed spec ran, on `Deletion deploys`", calls[-1][-1])

    def test_a_setup_that_fails_in_both_attempts_goes_to_the_agent(self):
        first = lost_run()
        for again in (lost_run(run_id=203), lost_run(run_id=203, failed={"Deletion loads": "timeout"})):
            code, calls, saved, _ = self.main_with([run(1), run(2), first], [check()], runs_again=[again])
            self.assertEqual((code, saved["verdict"]), (0, "failed"), list(again["failed"]))
            self.assertEqual([c[:2] for c in calls], [("feature_runs",), ("feature_runs", [3]), ("pr", "edit"), ("pr", "comment")])
            self.assertNotIn("reason", saved)
            comment = calls[-1][-1]
            self.assertIn("failed in setup before the fixed spec ran, on `Deletion deploys`, and the second attempt did not reach it either, so this change may have broken the setup", comment)
            self.assertIn(f"The fixed spec never ran in either attempt of [run 3](https://x/runs/203): its container's setup failed on `{list(again['failed'])[0]}`", comment)
            self.assertNotIn("The fixed spec did not pass in", comment)
            self.assertNotIn("gave no result", comment)

    def test_a_second_attempt_that_fails_elsewhere_or_fails_the_fixed_spec_goes_to_the_agent_the_usual_way(self):
        elsewhere = run(3, failed={"Fleet Grafana loads": "timeout"}, passed=0, conclusion="failure", targets={"Deletion blocks": "skipped"},
                        note="the fixed spec did not run: `Deletion blocks` skipped", run_id=203, skipped_because={"Deletion blocks": "requires enabled license server"})
        code, calls, saved, _ = self.main_with([run(1), run(2), lost_run()], [check()], runs_again=[elsewhere])
        self.assertEqual((code, saved["verdict"]), (0, "failed"), "the fixed spec skipped itself this time, next to a failure in another container")
        self.assertIn("The fixed spec did not pass in [run 3](https://x/runs/203): `Deletion blocks` skipped", calls[-1][-1])
        self.assertIn("A spec this PR does not touch failed in [run 3](https://x/runs/203): `Fleet Grafana loads`", calls[-1][-1])
        mine = run(3, failed={"Deletion blocks": "boom"}, targets={"Deletion blocks": "failed"}, run_id=203)
        code, calls, saved, _ = self.main_with([run(1), run(2), lost_run()], [check()], runs_again=[mine])
        self.assertEqual((code, saved["verdict"]), (0, "failed"))
        self.assertIn("The fixed spec did not pass in [run 3](https://x/runs/203): `Deletion blocks` failed", calls[-1][-1])

    def test_a_second_attempt_that_skips_the_fixed_spec_with_nothing_failing_keeps_the_first_and_asks_a_person(self):
        for again in (run(3, failed={}, passed=0, conclusion="failure", targets={"Deletion blocks": "skipped"}, note="the run failed outside the specs", run_id=203),
                      run(3, failed={}, passed=4, targets={"Deletion blocks": "skipped"}, note="the fixed spec did not run: `Deletion blocks` skipped", run_id=203),
                      run(3, status="timeout", conclusion=None, run_id=203, targets={})):
            code, calls, saved, _ = self.main_with([run(1), run(2), lost_run()], [check()], runs_again=[again])
            self.assertEqual((code, saved["verdict"], saved["needs_person"]), (1, "blocked", True), again["status"])
            self.assertEqual([r["id"] for r in saved["runs"]], [101, 102, 103], "the first attempt stands")
            if again["status"] == "completed":
                self.assertIn("The re-run of run 3 did not reach the fixed spec (", saved["reason"])
                self.assertNotIn("gave no result", saved["reason"])
            else:
                self.assertIn("run 3 (timeout) gave no result in the job's budget", saved["reason"])
            self.assertIn("so its first attempt stands", saved["reason"])

    def test_a_lost_second_attempt_of_a_run_that_had_passed_the_fixed_spec_keeps_the_first_and_hands_over(self):
        other = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        code, calls, saved, out = self.main_with([run(1), run(2), other], [check()], runs_again=[lost_run(run_id=203)])
        self.assertEqual((code, saved["verdict"], outputs(out)["verdict"]), (0, "ready", "ready"),
                         "the fixed spec passed in the first attempt and the retry lost its setup on a different spec: the first attempt counts")
        self.assertEqual([r["id"] for r in saved["runs"]], [101, 102, 103], "the attempt that ran the fixed spec stands")
        self.assertEqual(saved["runs_rerun"], [{"n": 3, "id": 103, "url": "https://x/runs/103", "failed": ["Fleet Grafana bounds"],
                                               "lost_retry": {"id": 203, "url": "https://x/runs/203", "failed": ["Deletion deploys"], "setup": "on `Deletion deploys`"}}])
        self.assertEqual(saved["unrelated"], [{"n": 3, "id": 103, "url": "https://x/runs/103", "specs": ["Fleet Grafana bounds"], "first_specs": ["Fleet Grafana bounds"]}])
        self.assertEqual([c[:2] for c in calls], [("feature_runs",), ("feature_runs", [3]), ("pr", "edit")], "no comment here: the hand-over step comments")
        self.assertIn("⚠️ One run failed on specs outside this fix, see the last comment.", calls[-1][-1])
        self.assertIn("run 3 failed on `Fleet Grafana bounds`, outside this fix, and its second attempt never reached the fixed spec, its setup failed on `Deletion deploys` "
                      "([first](https://x/runs/103), [second](https://x/runs/203))", verify_fix.unrelated_note(saved, "eng-qa"))

    def test_two_fixed_specs_lost_one_each_across_the_attempts_go_to_the_fixer_as_lost_apart(self):
        first = run(3, failed={"Deletion deploys": "OutOfSync"}, passed=40, conclusion="failure", targets={"Deletion blocks": "skipped", "Deletion keeps": "passed"})
        again = run(3, failed={"Deletion syncs": "boom"}, passed=40, conclusion="failure", targets={"Deletion blocks": "passed", "Deletion keeps": "skipped"}, run_id=203)
        code, calls, saved, _ = self.main_with([run(1), run(2), first], [check()], runs_again=[again])
        self.assertEqual((code, saved["verdict"]), (0, "failed"), "the fixer looks, and hears which attempt reached which spec")
        third = saved["runs"][2]
        self.assertEqual((third["id"], third.get("lost_twice"), third["lost_apart"]),
                         (203, None, {"first": {"id": 103, "url": "https://x/runs/103", "skipped": ["Deletion blocks"], "failed": ["Deletion deploys"], "setup": "on `Deletion deploys`"},
                           "skipped": ["Deletion keeps"], "setup": "on `Deletion syncs`"}))
        self.assertEqual(saved["runs_rerun"][0]["targets"], {"Deletion blocks": "skipped", "Deletion keeps": "passed"}, "the first attempt's target results travel to the fixer")
        self.assertIn("- The fixed specs never ran together in [run 3](https://x/runs/203): `Deletion blocks` never ran in [103](https://x/runs/103) (setup failed on `Deletion deploys`) "
                      "and `Deletion keeps` not in the second (setup failed on `Deletion syncs`); each fixed spec passed once", calls[-1][-1])
        self.assertNotIn("never ran in either attempt", calls[-1][-1])
        self.assertIn("- Run 3 was re-run once: its first attempt [103](https://x/runs/103) reached `Deletion keeps` but not `Deletion blocks` (setup failed on `Deletion deploys`), "
                      "and the second attempt reached the other, see Why", calls[-1][-1], "the facts bullet names what the first attempt reached, not a setup failure before the fixed spec")
        self.assertNotIn("failed in setup before the fixed spec ran", calls[-1][-1])
        same = run(3, failed={"Deletion syncs": "boom"}, passed=40, conclusion="failure", targets={"Deletion blocks": "skipped", "Deletion keeps": "passed"}, run_id=203)
        code, calls, saved, _ = self.main_with([run(1), run(2), first], [check()], runs_again=[same])
        self.assertEqual((saved["verdict"], saved["runs"][2].get("lost_twice"), saved["runs"][2]["never_ran"]), ("failed", True, ["Deletion blocks"]))
        self.assertIn("- `Deletion blocks` never ran in either attempt of [run 3](https://x/runs/203): its container's setup failed on `Deletion syncs`", calls[-1][-1])

    def test_a_lost_second_attempt_still_lets_a_red_check_be_re_run(self):
        other = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        code, calls, saved, _ = self.main_with([run(1), run(2), other], [check(conclusion="failure", run_id=7)], checks_later=[check(run_id=7)], rerun=[7],
                                               runs_again=[lost_run(run_id=203)])
        self.assertEqual((code, saved["verdict"], saved["checks_rerun"]), (0, "ready", [7]), "the red check gets its usual re-run")
        self.assertEqual([c[:2] for c in calls], [("feature_runs",), ("feature_runs", [3]), ("rerun", [7]), ("pr", "edit")])

    def test_a_retry_that_loses_setup_on_the_spec_the_first_attempt_failed_is_the_fixers(self):
        other = run(3, failed={"Deletion deploys": "OutOfSync"}, passed=57)
        code, calls, saved, _ = self.main_with([run(1), run(2), other], [check()], runs_again=[lost_run(run_id=203)])
        self.assertEqual((code, saved["verdict"]), (0, "failed"), "the same spec failed in both attempts: not a lost retry, the fixer looks")
        self.assertEqual([r["id"] for r in saved["runs"]], [101, 102, 203])
        self.assertEqual(saved["runs_rerun"][0]["twice"], ["Deletion deploys"])
        self.assertIn("`Deletion deploys` failed in both attempts of [run 3](https://x/runs/203), so this change may have broken it", calls[-1][-1])

    def test_the_9652_shape_a_lost_run_a_green_second_attempt_and_a_red_check_re_run_ends_ready(self):
        code, calls, saved, _ = self.main_with([run(1), run(2), lost_run()], [check(conclusion="failure", run_id=7)], checks_later=[check(run_id=7)], rerun=[7],
                                               runs_again=[run(3, run_id=203)])
        self.assertEqual((code, saved["verdict"], saved["checks_rerun"]), (0, "ready", [7]))
        self.assertEqual([c[:2] for c in calls], [("feature_runs",), ("feature_runs", [3]), ("rerun", [7]), ("pr", "edit")])
        self.assertNotIn("unrelated", saved, "the second attempt was clean: nothing to note at the hand-over")

    def test_a_lost_run_is_not_dispatched_again_without_the_budget(self):
        _, calls, saved, _ = self.main_with([run(1), run(2), lost_run()], [check()], runs_again=[run(3, run_id=203)], first_took=100 * 60, extra=("--total-min", "150"))
        self.assertEqual((saved["verdict"], [c[:2] for c in calls]), ("failed", [("feature_runs",), ("pr", "edit"), ("pr", "comment")]))
        self.assertIn("The fixed spec never ran in [run 3](https://x/runs/103): its container's setup failed on `Deletion deploys`", calls[-1][-1])

    def test_a_lost_run_without_a_re_run_tells_the_person_what_happened(self):
        lost = lost_run()
        code, calls, saved, _ = self.main_with([run(1), run(2), lost], [check()], round_no=3, extra=("--rerun-checks", "0"))
        self.assertEqual((code, saved["verdict"], saved["needs_person"]), (1, "failed", True))
        self.assertIn("- The fixed spec never ran in [run 3](https://x/runs/103): its container's setup failed on `Deletion deploys`", calls[-1][-1])
        self.assertNotIn("A spec this PR does not touch", calls[-1][-1])
        self.assertNotIn("mark this PR ready", calls[-1][-1], "the fix was never exercised in that run")

    def test_no_re_run_when_the_fixed_spec_failed_elsewhere_the_budget_is_short_or_the_switch_is_off(self):
        other = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        mine = run(1, failed={"Deletion blocks": "boom"}, targets={"Deletion blocks": "failed"})
        for runs, extra in (([mine, run(2), other], ()), ([run(1), run(2), other], ("--total-min", "10")), ([run(1), run(2), other], ("--rerun-checks", "0"))):
            _, calls, saved, _ = self.main_with(runs, [check()], runs_again=[run(3, run_id=203)], extra=extra)
            self.assertEqual((saved["verdict"], [c[:2] for c in calls]), ("failed", [("feature_runs",), ("pr", "edit"), ("pr", "comment")]), extra)
            self.assertNotIn("runs_rerun", saved)

    def test_a_red_check_is_re_run_after_the_second_attempt_too(self):
        other = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        code, calls, saved, _ = self.main_with([run(1), run(2), other], [check(conclusion="failure", run_id=7)], checks_later=[check(run_id=7)], rerun=[7],
                                               runs_again=[run(3, failed={"Fleet Grafana scopes": "403"}, passed=57, run_id=203)])
        self.assertEqual((code, saved["verdict"], saved["checks_rerun"]), (0, "ready", [7]))
        self.assertEqual([c[:2] for c in calls], [("feature_runs",), ("feature_runs", [3]), ("rerun", [7]), ("pr", "edit")])
        self.assertEqual([u["n"] for u in saved["unrelated"]], [3])
        self.assertEqual(self.owns[1], {101, 102, 103, 203}, "the second attempt is a feature run too, left out of the PR checks")

    def test_no_second_attempt_when_a_sibling_run_gave_no_result(self):
        other = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        code, calls, saved, _ = self.main_with([run(1), run(2, status="timeout", conclusion=None, note="timeout"), other], [check()], runs_again=[run(3, run_id=203)])
        self.assertEqual((code, saved["verdict"], [c[:2] for c in calls]), (1, "blocked", [("feature_runs",), ("pr", "edit"), ("pr", "comment")]), "a re-run cannot change a blocked round")
        self.assertIn("- ⚠️ [Run 2](https://x/runs/102) · timeout\n", calls[-1][-1], "a run without a result says so once")
        lost = dict(run(2, status=None, conclusion=None, note="not found"), id=None, url="")
        self.assertIn("- ⚠️ Run 2 · not found", "\n".join(verify_fix.round_lines(result([lost], [check()]))))

    def test_an_accepted_second_attempt_is_marked_as_taken_not_as_failed(self):
        other = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        _, calls, saved, _ = self.main_with([run(1), run(2), other], [check()], runs_again=[run(3, failed={"Fleet Grafana scopes": "403"}, passed=57, run_id=203)])
        self.assertIn("- ⚠️ [Run 3](https://x/runs/203) · 57 of 58 passed, failed: `Fleet Grafana scopes`", calls[-1][-1])
        two = dict(saved, unrelated=saved["unrelated"] + [dict(saved["unrelated"][0], n=2)])
        self.assertIn("⚠️ 2 runs failed on specs outside this fix", verify_fix.status_text(two, False))

    def test_the_second_attempt_s_wait_ends_at_the_budget(self):
        other = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        self.main_with([run(1), run(2), other], [check()], runs_again=[run(3, run_id=203)])
        self.assertEqual(self.again_waits, [150], "the full wait when the budget allows")
        self.main_with([run(1), run(2), other], [check()], runs_again=[run(3, run_id=203)], extra=("--total-min", "30"))
        self.assertTrue(1 <= self.again_waits[0] <= 30, f"the wait is cut to what is left of the budget: {self.again_waits}")

    def test_the_re_run_needs_the_time_the_first_attempt_took(self):
        other = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        _, calls, saved, _ = self.main_with([run(1), run(2), other], [check()], runs_again=[run(3, run_id=203)], first_took=100 * 60, extra=("--total-min", "150"))
        self.assertEqual((saved["verdict"], [c[:2] for c in calls]), ("failed", [("feature_runs",), ("pr", "edit"), ("pr", "comment")]), "50 minutes left cannot hold a run that took 100")
        self.assertNotIn("runs_rerun", saved)
        _, calls, saved, _ = self.main_with([run(1), run(2), other], [check()], runs_again=[run(3, run_id=203)], first_took=100 * 60, extra=("--total-min", "220"))
        self.assertEqual((saved["verdict"], [c[:2] for c in calls], self.again_waits), ("ready", [("feature_runs",), ("feature_runs", [3]), ("pr", "edit")], [120]), "120 minutes left can")

    def test_a_second_attempt_without_a_result_keeps_the_first_and_asks_a_person(self):
        other = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        other_run = lambda n: run(n, failed={"Fleet Grafana bounds": "403"}, passed=57)  # noqa: E731
        code, calls, saved, _ = self.main_with([run(1), run(2), other], [check()], runs_again=[run(3, status="timeout", conclusion=None, note="timeout", run_id=203)])
        self.assertEqual((code, saved["verdict"], [c[:2] for c in calls]), (1, "blocked", [("feature_runs",), ("feature_runs", [3]), ("pr", "edit"), ("pr", "comment")]))
        self.assertEqual((saved["runs"][2]["id"], saved["runs"][2]["failed"]), (103, {"Fleet Grafana bounds": "403"}), "the completed first attempt, not the timed-out second")
        self.assertEqual(saved["runs_rerun"][0]["again"], {"id": 203, "url": "https://x/runs/203", "note": "timeout"})
        self.assertEqual(saved["reason"], "The re-run of run 3 (timeout) gave no result in the job's budget, so its first attempt stands")
        comment = calls[-1][-1]
        self.assertIn("- Run 3 was re-run once, but [203](https://x/runs/203) gave no result (timeout), so its first attempt is shown", comment)
        self.assertIn("A spec this PR does not touch failed in [run 3](https://x/runs/103): `Fleet Grafana bounds`", comment)
        self.assertIn("- Or mark this PR ready for review if you agree the failure is not in this fix", comment, "the fix itself is fine")
        self.assertEqual(saved["person_next"], "re-run the verification, or mark it ready if the failure is not in this fix")
        self.assertNotIn("No result from", comment, "the first attempt has a result")
        empty = run(3, passed=0, conclusion="failure", note="no report, the run failed before the specs", targets={"Deletion blocks": "absent"}, run_id=203)
        code, calls, saved, _ = self.main_with([run(1), run(2), other], [check()], runs_again=[empty])
        self.assertEqual((code, saved["verdict"], saved["runs"][2]["id"], saved["runs_rerun"][0]["again"]["note"]), (1, "blocked", 103, "no report, the run failed before the specs"),
                         "a second attempt that completed without a spec result is no result either: the first attempt stands")
        self.assertIn("- Or mark this PR ready for review if you agree the failure is not in this fix", calls[-1][-1])
        timed_out = run(1, status="timeout", conclusion=None, note="timeout", run_id=201)
        broke = run(3, failed={"Deletion blocks": "boom"}, targets={"Deletion blocks": "failed"}, run_id=203)
        code, calls, saved, _ = self.main_with([other_run(1), run(2), other], [check()], runs_again=[timed_out, broke])
        self.assertEqual((code, saved["verdict"], [r["id"] for r in saved["runs"]]), (0, "failed", [101, 102, 203]), "a sibling re-run that failed the fixed spec outranks a re-run without a result: the fixer revises")
        self.assertNotIn("gave no result in the job's budget", saved.get("reason", ""))
        lost = dict(run(3, status=None, conclusion=None, note="not found"), id=None, url="")
        _, calls, saved, _ = self.main_with([run(1), run(2), other], [check()], runs_again=[lost])
        self.assertEqual((saved["verdict"], saved["runs"][2]["id"], saved["owns"] if "owns" in saved else self.owns[0]), ("blocked", 103, {101, 102, 103}), "a run never found adds no id")
        self.assertIn("- Run 3 was re-run once, but it gave no result (not found), so its first attempt is shown", calls[-1][-1])
        self.assertNotIn("Or mark this PR ready", verify_fix.can_do(dict(saved, runs_rerun=[])), "blocked for another reason: no offer")

    def test_a_run_with_a_suite_failure_is_not_dispatched_again_even_when_the_fixed_spec_passed(self):
        other = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57, suite=["AfterSuite failed"])
        code, calls, saved, _ = self.main_with([run(1), run(2), other], [check()], runs_again=[run(3, run_id=203)])
        self.assertEqual((code, saved["verdict"], [c[:2] for c in calls]), (0, "failed", [("feature_runs",), ("pr", "edit"), ("pr", "comment")]))
        self.assertNotIn("mark this PR ready", calls[-1][-1])
        self.assertNotIn("mark this PR ready", verify_fix.comment_text(dict(saved, round=3), "", "eng-qa", True), "a suite failure is the agent's, never a case for marking ready")

    def test_two_attempts_that_fail_different_specs_outside_the_fix_name_both(self):
        first = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        second = run(3, failed={"Fleet Grafana scopes": "403"}, passed=57, run_id=203)
        code, calls, saved, _ = self.main_with([run(1), run(2), first], [check()], runs_again=[second])
        self.assertEqual((code, saved["verdict"]), (0, "ready"))
        self.assertEqual(saved["unrelated"], [{"n": 3, "id": 203, "url": "https://x/runs/203", "specs": ["Fleet Grafana scopes"], "first_specs": ["Fleet Grafana bounds"]}])
        self.assertIn("run 3 failed on `Fleet Grafana bounds`, then on `Fleet Grafana scopes`, all outside this fix ([first](https://x/runs/103), [second](https://x/runs/203))",
                      verify_fix.unrelated_note(saved, "eng-qa"))
        same = dict(saved, unrelated=[dict(saved["unrelated"][0], first_specs=["Fleet Grafana scopes"])])
        self.assertIn("run 3 failed on `Fleet Grafana scopes`, outside this fix (", verify_fix.unrelated_note(same, "eng-qa"))


class NextRoundTest(unittest.TestCase):
    def next_round_with(self, pr, round_no=1, reason=None, raw=None, runs=None, checks=None, unsure=None, **more):
        calls, d = [], tempfile.mkdtemp()
        saved = result([run(1, failed={"Deletion blocks": "boom"}, targets={"Deletion blocks": "failed"})] if runs is None else runs, [check()] if checks is None else checks,
                       round_no=round_no, head_sha=PR["sha"], filter="feature: containsAny deletion", **more)
        with open(os.path.join(d, "verify.json"), "w") as f:
            json.dump(saved, f)
        agent_result = os.path.join(d, "agent-result.json")
        if reason is not None:
            with open(agent_result, "w") as f:
                json.dump(dict({"classification": "flaky", "action_taken": "none", "reason": reason}, **({"unsure": unsure} if unsure is not None else {})), f)
        if raw is not None:
            with open(agent_result, "w") as f:
                f.write(raw)
        out_file = os.path.join(d, "out")
        argv = ["verify_fix.py", "--pr", "42", "--next-round", "--max-rounds", "3", "--out", os.path.join(d, "verify.json"),
                "--agent-result", agent_result, "--github-output", out_file]
        with mock.patch.object(sys, "argv", argv), mock.patch.object(verify_fix, "pull_request", lambda repo, n: pr), \
                mock.patch.object(verify_fix, "gh", lambda *a: calls.append(a) or ""), \
                mock.patch.object(verify_fix, "gh_with_body", lambda text, *a: calls.append(a + (text,)) or (COMMENT_URL + "\n" if a[:2] == ("pr", "comment") else "")):
            code = verify_fix.main()
        with open(os.path.join(d, "verify.json")) as f:
            self.saved = json.load(f)  # what the Slack step reads afterwards
        self.out = open(out_file).read() if os.path.exists(out_file) else ""
        return code, calls

    def test_when_no_round_follows_the_thread_is_told_why_a_person_is_needed(self):
        self.next_round_with(PR, reason="not my fix: `Deletion allows` fails on password=[redacted]")
        self.assertEqual(self.saved["needs_person"], True)
        self.assertEqual(self.saved["person_why"], ["The fixer did not revise, so the PR stays a draft", "The fixer says: not my fix: `Deletion allows` fails on password=[redacted].",
                                                    "The fixed spec did not pass in run 1: `Deletion blocks` failed"],
                         "why a person is needed now comes first, then the fixer's own one or two sentences, then the verification's lines; the PR comment carries its full reason")
        self.next_round_with(PR, reason="The revise rules ended in an escalation. " + "word " * 80,
                             unsure="I cannot tell whether my fix or the cluster broke `Deletion blocks`.\nThe pod log of run 1 would settle it.")
        self.assertEqual(self.saved["person_why"][1], "The fixer says: I cannot tell whether my fix or the cluster broke `Deletion blocks`. The pod log of run 1 would settle it.",
                         "what the fixer is not sure about wins over its reason, on one line")
        self.next_round_with(PR, reason="First sentence. " + "word " * 80 + "end.")
        self.assertEqual(self.saved["person_why"][1], "The fixer says: First sentence.", "a long reason ends with its last whole sentence that fits")
        self.assertEqual(self.saved["person_next"], "look at the PR comment, then re-run the verification")
        self.assertEqual(self.saved["comment_url"], COMMENT_URL)
        self.assertEqual(outputs(self.out), {"needs-person": "true"})
        self.next_round_with(PR, raw="not json at all")
        self.assertEqual(self.saved["person_why"][0], "The fixer did not revise, so the PR stays a draft")
        self.assertFalse([w for w in self.saved["person_why"] if w.startswith("The fixer says")], "an unparsable answer says nothing")
        self.next_round_with(dict(PR, sha="fff999"), round_no=3)
        self.assertEqual(self.saved["person_why"][0], "3 rounds is the limit and the last revision is unverified")
        self.assertEqual(self.saved["person_next"], "review the last revision by hand, or re-run the verification")
        self.next_round_with(dict(PR, sha="fff999"))
        self.assertNotIn("needs_person", self.saved, "a next round is not a person's job")
        self.assertEqual(self.out, "")
        self.next_round_with(dict(PR, draft=False))
        self.assertNotIn("needs_person", self.saved, "a PR a person took over is not reported")

    def test_a_new_head_starts_the_next_round_with_the_same_filter(self):
        code, calls = self.next_round_with(dict(PR, sha="fff999"))
        self.assertEqual(code, 0)
        self.assertEqual(calls, [("workflow", "run", "flake-autopilot-verify.yaml", "--repo", REPO, "--ref", "main",
                                  "-f", "pr-number=42", "-f", "round=2", "-f", "ginkgo-label=feature: containsAny deletion")])

    def test_no_new_head_comments_with_the_agents_reason(self):
        code, calls = self.next_round_with(PR, reason="not my fix: `Deletion allows` fails on password=[redacted]")
        self.assertEqual(code, 0)
        self.assertEqual([c[:2] for c in calls], [("pr", "edit"), ("pr", "comment")])
        self.assertIn("> 🙋 **Status:** draft, needs a person. The fixer did not revise after round 1, see the last comment.", calls[0][-1])
        text = calls[1][-1]
        self.assertTrue(text.startswith("### 🙋 Needs a person: no revision after round 1\n\nThe fixer did not push a revision, so this PR stays a draft.\n\n**Why**\n"), text)
        self.assertIn("**What you can do**\n- [Re-run the verification](https://github.com/loft-sh/loft-enterprise/actions/workflows/flake-autopilot-verify.yaml) with PR 42, round 2, label `feature: containsAny deletion`", text)
        self.assertIn("<details>\n<summary>The fixer's full reason</summary>\n\nnot my fix: `Deletion allows` fails on password=[redacted]\n\n</details>", text, "the agent's prose is there, folded")
        code, calls = self.next_round_with(PR, raw="not json at all")
        self.assertNotIn("<details>", calls[1][-1], "an unparsable answer carries no reason")

    def test_a_check_still_red_after_its_re_run_asks_the_team_whether_the_flake_elsewhere_needs_a_ticket(self):
        red = {"name": "Run Ginkgo E2E tests", "url": "https://x/runs/7/job/1", "run_id": 7, "job_id": 1, "failed": {"tenant scope": "403"}, "suite_failures": [], "annotations": []}
        code, calls = self.next_round_with(PR, reason="not my fix", runs=[run(1), run(2), run(3)], checks=[check(conclusion="failure")], checks_rerun=[7], check_failures=[red])
        self.assertEqual((code, [c[:2] for c in calls]), (0, [("pr", "edit"), ("pr", "comment")]))
        self.assertIn("<summary>The fixer's full reason</summary>\n\nnot my fix", calls[1][-1])
        self.assertIn("[Run Ginkgo E2E tests](https://x/runs/7/job/1) stayed red after one re-run", calls[1][-1])
        self.assertIn("@loft-sh/eng-qa, decide whether that spec needs a ticket", calls[1][-1])
        _, calls = self.next_round_with(PR, reason="not my fix", runs=[run(1, failed={"Deletion blocks": "boom"}, targets={"Deletion blocks": "failed"})], checks=[check(conclusion="failure")], checks_rerun=[7], check_failures=[red])
        self.assertNotIn("decide whether", calls[1][-1], "a failed feature run is the fix's own problem")
        elsewhere = run(3, failed={"Fleet Grafana bounds": "403"}, passed=57)
        _, calls = self.next_round_with(PR, reason="not my fix", runs=[run(1), run(2), elsewhere], checks=[check(conclusion="failure")], checks_rerun=[7], check_failures=[red])
        self.assertIn("The fixed spec passed in every whole-feature run and [Run Ginkgo E2E tests](https://x/runs/7/job/1) stayed red after one re-run", calls[1][-1],
                      "a run that failed only outside the fix does not hide a check that stayed red")
        self.assertIn("@loft-sh/eng-qa, decide whether that spec needs a ticket", calls[1][-1])
        _, calls = self.next_round_with(PR, reason="not my fix", runs=[run(1)], checks=[check(conclusion="failure")], check_failures=[red])
        self.assertNotIn("decide whether", calls[1][-1], "one red result without a re-run is not yet a flake elsewhere")
        lint = {"name": "Lint the flake fix", "url": "https://x/runs/8/job/1", "run_id": 8, "job_id": 1, "failed": {}, "suite_failures": [], "annotations": ["a fixed delay added"]}
        _, calls = self.next_round_with(PR, reason="not my fix", runs=[run(1)], checks=[check(conclusion="failure", run_id=8)], checks_rerun=[8], check_failures=[lint])
        self.assertNotIn("decide whether", calls[1][-1], "a red check that ran no spec is not a flake elsewhere")
        _, calls = self.next_round_with(PR, reason="not my fix", runs=[run(1)], checks=[check(conclusion="failure")], checks_rerun=[9], check_failures=[red])
        self.assertNotIn("decide whether", calls[1][-1], "a check whose run was not the one re-run is not named")

    def test_a_pr_a_person_closed_or_took_over_gets_no_round_and_no_comment(self):
        for pr in (dict(PR, sha="fff999", draft=False), dict(PR, sha="fff999", state="closed"), dict(PR, state="closed")):
            code, calls = self.next_round_with(pr)
            self.assertEqual((code, calls), (0, []), f"draft {pr['draft']}, {pr['state']}")

    def test_the_round_limit_holds_even_when_a_revision_was_pushed(self):
        code, calls = self.next_round_with(dict(PR, sha="fff999"), round_no=3)
        self.assertEqual(code, 0)
        self.assertEqual([c[:2] for c in calls], [("pr", "edit"), ("pr", "comment")])
        self.assertIn("### 🙋 Needs a person: 3 rounds is the limit", calls[1][-1])
        self.assertIn("> 🙋 **Status:** draft, needs a person. 3 rounds is the limit and the last revision is unverified, see the last comment.", calls[0][-1])


class RerunRedChecksTest(unittest.TestCase):
    def test_only_a_run_seen_to_start_again_counts_a_refusal_and_a_run_that_never_restarts_do_not(self):
        calls, clock, attempts = [], [1000.0], {7: [1, 1, 2], 9: [1], 11: [1]}

        def api(path):
            seq = attempts[int(path.rsplit("/", 1)[1])]
            return {"run_attempt": seq.pop(0) if len(seq) > 1 else seq[0], "status": "completed"}

        def gh(*a):
            calls.append(a)
            if a[2] == "9":
                raise RuntimeError("HTTP 403")
            return ""
        no_run = {"id": 5, "name": "no run", "status": "completed", "conclusion": "failure", "url": "", "run_id": None, "job_id": None}
        checks = [check(conclusion="failure", run_id=7), check(name="twice", conclusion="failure", run_id=7, check_id=72), check(run_id=8),
                  check(name="lint", conclusion="failure", run_id=9, check_id=91), check(name="stuck", conclusion="failure", run_id=11, check_id=111), no_run]
        self.assertEqual(verify_fix.red_runs(checks), [7, 9, 11])
        with mock.patch.object(verify_fix, "gh_api", api), mock.patch.object(verify_fix, "gh", gh), \
                mock.patch.object(verify_fix.time, "time", lambda: clock[0]), mock.patch.object(verify_fix.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s)):
            self.assertEqual(verify_fix.rerun_red_checks(REPO, checks, 1000.0 + 90), [7], "9 was refused, 11 never started again before the deadline")
        self.assertEqual([c[2] for c in calls], ["7", "9", "11"])
        self.assertEqual(attempts[7], [2], "the wait read the run until its attempt moved on")


class HandOverTest(unittest.TestCase):
    def hand_over_with(self, verdict, pr=PR, token="app", checks_after=None, answer=None, reviewers="", settle=(), extra=None, pr_later=None):
        """`answer(args)` is what `gh`/`gh_as` return or raise for a call; `checks_after` are the checks after the ready flip;
        `pr_later` is the PR as read again after the wait."""
        calls, d = [], tempfile.mkdtemp()
        self.waits, self.settles = [], []
        prs = [pr, pr_later or pr]
        saved = result([run(1), run(2), run(3)], [check()], verdict=verdict, head_sha=PR["sha"], **(extra or {}))
        with open(os.path.join(d, "verify.json"), "w") as f:
            json.dump(saved, f)

        def gh(*a):
            calls.append(a)
            return answer(a) if answer else ""

        def gh_as(tok, *a):
            calls.append((tok,) + a)
            return answer((tok,) + a) if answer else ""

        def pr_checks(repo, sha, own, deadline):
            self.settles.append((sha, own, deadline - time.time()))
            if checks_after == "unreadable":
                raise RuntimeError("gh api failed: 502 Bad Gateway, token=[redacted]")
            return checks_after if checks_after is not None else [check()]
        argv = ["verify_fix.py", "--pr", "42", "--hand-over", "--reviewers", reviewers, "--out", os.path.join(d, "verify.json"), *settle]
        with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, {"REVIEW_TOKEN": token}), \
                mock.patch.object(verify_fix, "pull_request", lambda repo, n: prs.pop(0) if len(prs) > 1 else prs[0]), mock.patch.object(verify_fix.time, "sleep", self.waits.append), \
                mock.patch.object(verify_fix, "pr_checks", pr_checks), mock.patch.object(verify_fix, "gh", gh), \
                mock.patch.object(verify_fix, "gh_as", gh_as), mock.patch.object(verify_fix, "gh_with_body", lambda text, *a: calls.append(a + (text,))):
            code = verify_fix.main()
        with open(os.path.join(d, "verify.json")) as f:
            return code, calls, json.load(f)

    def test_ready_marks_the_pr_ready_asks_the_team_and_comments(self):
        code, calls, saved = self.hand_over_with("ready")
        self.assertEqual(code, 0)
        self.assertEqual([c[:2] for c in calls], [("pr", "ready"), ("app", "api"), ("pr", "edit"), ("pr", "comment")])
        self.assertIn("### ✅ Verified, ready for review\n\n- ✅ [Run 1](https://x/runs/101) · 5 of 5 passed\n- ✅ [Run 2](https://x/runs/102) · 5 of 5 passed\n"
                      "- ✅ [Run 3](https://x/runs/103) · 5 of 5 passed\n- ✅ PR checks · 1 of 1 green\n\nMarked ready for review. Review requested from team `eng-qa`.", calls[-1][-1])
        self.assertIn("> ✅ **Status:** verified in round 1, ready for review.", calls[-2][-1], "the body's status line")
        self.assertEqual(saved["review_requested"], "team `eng-qa`")

    def test_the_body_is_read_again_after_the_wait_so_an_edit_made_meanwhile_is_kept(self):
        code, calls, _ = self.hand_over_with("ready", pr_later=dict(PR, body="edited during the wait"))
        self.assertEqual(code, 0)
        edit = [c for c in calls if c[:2] == ("pr", "edit")][0][-1]
        self.assertIn("\n\nedited during the wait", edit)
        self.assertNotIn("Opened by the flake fixer bot", edit)

    def test_a_lost_second_attempt_is_a_feature_run_too_not_a_check_that_went_red(self):
        extra = {"unrelated": [{"n": 3, "id": 103, "url": "https://x/runs/103", "specs": ["Fleet Grafana bounds"], "first_specs": ["Fleet Grafana bounds"]}],
                 "runs_rerun": [{"n": 3, "id": 103, "url": "https://x/runs/103", "failed": ["Fleet Grafana bounds"],
                                 "lost_retry": {"id": 203, "url": "https://x/runs/203", "failed": ["Deletion deploys"]}}]}
        code, calls, saved = self.hand_over_with("ready", extra=extra)
        self.assertEqual(code, 0)
        self.assertEqual(self.settles[0][1], {101, 102, 103, 203}, "the retry that lost its setup is left out of the PR checks after the flip")
        self.assertEqual(verify_fix.own_run_ids({"runs": [{"id": 1}], "runs_rerun": [{"id": 2, "again": {"id": 3}}, {"id": None, "lost_retry": {"id": None}}]}), {1, 2, 3})

    def test_a_pr_handed_over_with_a_failure_outside_the_fix_carries_the_note(self):
        extra = {"unrelated": [{"n": 3, "id": 203, "url": "https://x/runs/203", "specs": ["Fleet Grafana bounds"]}],
                 "runs_rerun": [{"n": 3, "id": 99, "url": "https://x/runs/99", "failed": ["Fleet Grafana bounds"]}]}
        code, calls, saved = self.hand_over_with("ready", extra=extra)
        self.assertEqual(code, 0)
        self.assertEqual(self.settles[0][1], {101, 102, 103, 99}, "the failed first attempt is a feature run too, not a check that went red after the flip")
        self.assertIn("⚠️ **Note** · run 3 failed on `Fleet Grafana bounds`, outside this fix ([first](https://x/runs/99), [second](https://x/runs/203)). "
                      "The fixed spec passed in every run, so the PR is handed over anyway; @loft-sh/eng-qa, decide whether those specs need a ticket.\n"
                      "Marked ready for review. Review requested from team `eng-qa`.", calls[-1][-1])
        self.assertIn("> ✅ **Status:** verified in round 1, ready for review. ⚠️ One run failed on specs outside this fix, see the last comment.", calls[-2][-1])
        extra["unrelated"][0]["first_specs"] = ["Fleet Grafana scopes"]
        _, calls, _ = self.hand_over_with("ready", extra=extra)
        self.assertIn("run 3 failed on `Fleet Grafana scopes`, then on `Fleet Grafana bounds`, all outside this fix ([first](https://x/runs/99), [second](https://x/runs/203))", calls[-1][-1])

    def test_the_hand_over_waits_for_the_checks_the_flip_starts_and_names_one_that_did_not_end_green(self):
        _, calls, saved = self.hand_over_with("ready")
        (sha, own, window), = self.settles
        self.assertEqual((self.waits, sha, own), ([90], PR["sha"], {101, 102, 103}), "a grace for the checks to register, then the wait, the feature runs left out")
        self.assertTrue(14 * 60 < window <= 15 * 60, f"the wait runs to the 15 minute deadline, not to now: {window}")
        self.assertEqual(saved["checks_after_ready"], {"red": [], "pending": []})
        self.assertNotIn("After the flip", calls[-1][-1])
        self.hand_over_with("ready", settle=("--settle-min", "3"))
        self.assertTrue(2 * 60 < self.settles[0][2] <= 3 * 60, "--settle-min sets the window")
        bugbot = check(name="Cursor Bugbot", conclusion="failure", run_id=9)
        _, calls, saved = self.hand_over_with("ready", checks_after=[check(), bugbot])
        self.assertEqual(saved["checks_after_ready"], {"red": [{"name": "Cursor Bugbot", "url": bugbot["url"]}], "pending": []})
        self.assertIn(f"After the flip, [Cursor Bugbot]({bugbot['url']}) went red, please look.", calls[-1][-1])
        slow = check(name="Cursor Bugbot", status="in_progress", conclusion=None, run_id=9)
        _, calls, saved = self.hand_over_with("ready", checks_after=[slow])
        self.assertEqual(saved["checks_after_ready"]["pending"], [{"name": "Cursor Bugbot", "url": slow["url"]}])
        self.assertIn("was still running at the deadline, please look.", calls[-1][-1])
        _, calls, saved = self.hand_over_with("ready", checks_after=[bugbot, check(name="slow", status="in_progress", conclusion=None, run_id=10)])
        self.assertIn(f"After the flip, [Cursor Bugbot]({bugbot['url']}), [slow](", calls[-1][-1])
        self.assertIn("did not end green, please look.", calls[-1][-1], "red and still running together")

    def test_checks_that_cannot_be_read_after_the_flip_do_not_end_the_hand_over(self):
        code, calls, saved = self.hand_over_with("ready", checks_after="unreadable")
        self.assertEqual(code, 0)
        self.assertEqual([c[:2] for c in calls], [("pr", "ready"), ("app", "api"), ("pr", "edit"), ("pr", "comment")], "the review is still asked and the PR still told")
        self.assertEqual(saved["checks_after_ready"], {"red": [], "pending": [], "unread": "gh api failed: 502 Bad Gateway, token=[redacted]"})
        self.assertIn("The checks after the flip could not be read (gh api failed: 502 Bad Gateway, token=[redacted]), please look.", calls[-1][-1])
        self.assertEqual(saved["marked_ready"], True)

    def test_ready_falls_back_to_the_app_token_when_the_job_token_may_not_mark_the_pr_ready(self):
        def answer(a):
            if a[:2] == ("pr", "ready"):
                raise RuntimeError("gh pr ready failed: Resource not accessible by integration")
            return ""
        code, calls, saved = self.hand_over_with("ready", answer=answer)
        self.assertEqual(code, 0)
        self.assertEqual([c[:2] for c in calls], [("pr", "ready"), ("app", "pr"), ("app", "api"), ("pr", "edit"), ("pr", "comment")])
        self.assertEqual((saved["marked_ready"], len(self.settles)), (True, 1))

    def test_a_refused_ready_flip_still_asks_the_review_tells_the_pr_and_ends_well(self):
        def refuse(a):
            if "ready" in a[:3]:  # the job token's and the app token's `gh pr ready` alike
                raise RuntimeError("gh pr ready failed: Resource not accessible by integration (markPullRequestReadyForReview)")
            return ""
        code, calls, saved = self.hand_over_with("ready", answer=refuse)
        self.assertEqual(code, 0)
        self.assertEqual([c[:2] for c in calls], [("pr", "ready"), ("app", "pr"), ("app", "api"), ("pr", "edit"), ("pr", "comment")])
        self.assertIn("### 🙋 Verified, but still a draft", calls[-1][-1])
        self.assertIn("The bot could not mark it ready, a person has to. Review requested from team `eng-qa`.", calls[-1][-1])
        self.assertIn("> 🙋 **Status:** verified in round 1, but the bot could not mark it ready. A person has to.", calls[-2][-1])
        self.assertEqual((saved["marked_ready"], saved["review_requested"], saved["checks_after_ready"]), (False, "team `eng-qa`", {"red": [], "pending": []}))
        self.assertEqual(self.settles, [], "no flip, nothing new to wait for")

    def test_a_team_request_the_code_owners_already_made_counts_as_asked(self):
        def answer(a):
            if "requested_reviewers" in " ".join(a) and a[0] == "app":
                raise RuntimeError("gh api -X POST failed: gh: Validation Failed (HTTP 422)")
            return "eng-qa\n" if a[:2] == ("api", f"repos/{REPO}/pulls/42") else ""
        code, calls, saved = self.hand_over_with("ready", answer=answer, reviewers="anvesh-loft")
        self.assertEqual(code, 0)
        self.assertEqual([c[:3] for c in calls], [("pr", "ready", "42"), ("app", "api", "-X"), ("app", "api", f"repos/{REPO}/pulls/42"), ("api", f"repos/{REPO}/pulls/42", "--jq"),
                                                  ("pr", "edit", "42"), ("pr", "comment", "42")], "the app token reads first, the job token second")
        self.assertEqual(saved["review_requested"], "team `eng-qa`")
        self.assertIn("Review requested from team `eng-qa`", calls[-1][-1])

        def refused(a):
            if "requested_reviewers" in " ".join(a) and a[0] == "app":
                raise RuntimeError("gh api -X POST failed: gh: Validation Failed (HTTP 422)")
            return ""
        _, calls, saved = self.hand_over_with("ready", answer=refused, reviewers="anvesh-loft")
        self.assertEqual([c[:3] for c in calls][2:], [("app", "api", f"repos/{REPO}/pulls/42"), ("api", f"repos/{REPO}/pulls/42", "--jq"), ("pr", "edit", "42"), ("pr", "comment", "42")],
                         "no read shows the team, but the bot flipped the PR in this hand-over: the code owners asked the team, nobody else is")
        self.assertEqual(saved["review_requested"], "team `eng-qa`")

        def unreadable(a):
            if "requested_reviewers" in " ".join(a) and a[0] == "app":
                raise RuntimeError("gh api -X POST failed: gh: Validation Failed (HTTP 422)")
            if a[:2] == ("api", f"repos/{REPO}/pulls/42"):
                raise RuntimeError("gh api failed: 502")
            return ""
        code, calls, saved = self.hand_over_with("ready", answer=unreadable, reviewers="anvesh-loft")
        self.assertEqual((code, saved["review_requested"], [c[:3] for c in calls][-2:]), (0, "team `eng-qa`", [("pr", "edit", "42"), ("pr", "comment", "42")]), "an unreadable PR after the flip: the same")

        def no_flip(a):
            if "ready" in a[:3]:
                raise RuntimeError("gh pr ready failed: Resource not accessible by integration (markPullRequestReadyForReview)")
            if "requested_reviewers" in " ".join(a) and a[0] == "app":
                raise RuntimeError("gh api -X POST failed: gh: Validation Failed (HTTP 422)")
            return ""
        _, calls, saved = self.hand_over_with("ready", answer=no_flip, reviewers="anvesh-loft")
        self.assertEqual((saved["marked_ready"], saved["review_requested"]), (False, "anvesh-loft"), "no flip, no read shows the team: the people are asked")
        self.assertEqual([c[:3] for c in calls][-3], ("api", "-X", "POST"))

    def test_the_ready_comment_names_the_state_the_pr_is_in(self):
        r = result([run(1)], [check()], verdict="ready", head_sha=PR["sha"])
        self.assertIn("Marked ready for review. Review requested from anvesh-loft.", comment_text(r, "anvesh-loft", "eng-qa", False))
        self.assertIn("The bot could not mark it ready, a person has to. @loft-sh/eng-qa please review.", comment_text(r, "", "eng-qa", False, marked_ready=False))

    def test_the_last_round_comment_asks_the_team_about_a_check_that_stayed_red(self):
        red = {"name": "Run Ginkgo E2E tests", "url": "https://x/runs/7/job/1", "run_id": 7, "job_id": 1, "failed": {"tenant scope": "403"}, "suite_failures": [], "annotations": []}
        r = result([run(1), run(2), run(3)], [check(conclusion="failure")], round_no=3, checks_rerun=[7], check_failures=[red])
        text = comment_text(r, "", "eng-qa", True)
        self.assertIn("### 🙋 Needs a person: round 3 failed and 3 rounds is the limit", text)
        self.assertIn("\n\nThe fixed spec passed in every whole-feature run and [Run Ginkgo E2E tests](https://x/runs/7/job/1) stayed red after one re-run", text)
        self.assertIn("@loft-sh/eng-qa, decide whether that spec needs a ticket", text)
        self.assertNotIn("decide whether", comment_text(r, "", "eng-qa", False), "before the last round the agent revises and the next-round comment asks")

    def test_nothing_happens_unless_the_pr_is_still_the_verified_draft(self):
        self.assertEqual(self.hand_over_with("failed")[:2], (0, []))
        code, calls, _ = self.hand_over_with("ready", pr=dict(PR, sha="fff999"))
        self.assertEqual((code, [c[:2] for c in calls]), (1, [("pr", "edit")]), "still the bot's draft: the body says the head moved")
        self.assertIn("> 🙋 **Status:** the head moved to fff999 after round 1 was verified, re-run the verification.", calls[0][-1])
        code, calls, _ = self.hand_over_with("ready", pr=dict(PR, draft=False))
        self.assertEqual((code, calls), (1, []), "a person took it over: not touched")
        code, calls, _ = self.hand_over_with("ready", pr=dict(PR, sha="fff999", state="closed"))
        self.assertEqual((code, calls), (1, []))


class WorkflowTest(unittest.TestCase):
    def test_the_autopilot_starts_the_verification_of_a_pr_the_agent_opened(self):
        with open(os.path.join(WORKFLOWS, "flake-autopilot.yaml")) as f:
            text = f.read()
        self.assertIn("      actions: write\n      pull-requests: write\n", text, "the fix job dispatches the verification")
        self.assertIn('--github-output "$GITHUB_OUTPUT"', text)
        self.assertIn("if: ${{ !cancelled() && steps.record.outputs.pr-number != '' && needs.select.outputs.release == '' }}", text,
                      "a release run is triage only: nothing is verified even if a pull request number came back")
        self.assertIn('gh workflow run flake-autopilot-verify.yaml --repo "$GITHUB_REPOSITORY" --ref main -f "pr-number=$PR_NUMBER" -f "round=1" -f "ginkgo-label=$GINKGO_LABEL"', text)
        self.assertIn("GINKGO_LABEL: ${{ matrix.group.filter }}", text)

    def test_the_verification_workflow_runs_the_whole_feature_three_times_hands_over_when_ready_and_revises_at_most_twice(self):
        with open(os.path.join(WORKFLOWS, "flake-autopilot-verify.yaml")) as f:
            text = f.read()
        self.assertIn("--runs 3", text)
        self.assertIn("--hand-over --team eng-qa", text)
        self.assertLess(text.index("id: verify"), text.index("id: app"), "the app token lives an hour: minted after the wait, when the PR is ready")
        self.assertEqual(text.count("if: ${{ !cancelled() && steps.verify.outputs.verdict == 'ready' }}"), 2)
        self.assertIn("permission-pull-requests: write", text)
        self.assertIn("permission-contents: write", text, "marking a PR ready needs contents write too (probe #9412)")
        self.assertIn("if: ${{ !cancelled() && needs.verify.outputs.verdict == 'failed' && fromJSON(inputs.round) < 3 }}", text)
        self.assertIn('log-output: "false"', text)
        self.assertNotIn("steps.agent.outputs.result }}", text)
        self.assertIn("AGENT_RESULT_FILE: ${{ steps.agent.outputs.result-file }}", text)
        self.assertIn('--next-round --max-rounds 3 --out "$WORK_DIR/verify.json" --agent-result "$WORK_DIR/agent-result.json"', text,
                      "the pushed head decides the next round, in the script, under test")
        self.assertIn("timeout-minutes: 360", text, "covers the 150 minute run wait, the 120 minute checks wait and one re-run inside the 330 minute budget")
        self.assertIn("github.ref_name == github.event.repository.default_branch", text, "a dispatch from a branch must not run a workflow the bot could edit")
        self.assertIn("concurrency:\n  group: flake-autopilot-verify-${{ inputs.pr-number }}", text)
        for permission in ("      id-token: write\n", "      actions: write\n", "      checks: read\n"):
            self.assertIn(permission, text)

    def test_the_revise_job_runs_the_same_session_as_the_fix_job(self):
        keys = ("github-app-", "ANTHROPIC_", "provider:", "agent:", "vault-id:", "session-timeout-seconds:", "log-output:")

        def session_lines(name, start=None, end=None):
            with open(os.path.join(WORKFLOWS, name)) as f:
                text = f.read()
            text = text[text.index(start):text.index(end)] if start else text
            return sorted(line.strip() for line in text.splitlines() if line.strip().startswith(keys))
        fix, revise = session_lines("flake-autopilot.yaml", "  fix:\n", "  ticket-verdict:\n"), session_lines("flake-autopilot-verify.yaml", "  revise:\n", "      - name: Record the answer\n")
        self.assertEqual(len([line for line in fix if line.startswith("github-app-")]), 4, "the fix job passes the four QA App inputs to ai-step")
        self.assertEqual(len([line for line in fix if line.startswith("ANTHROPIC_")]), 4, "the four workspace ids of the keyless sign-in")
        triage = "agent: ${{ needs.select.outputs.release != '' && 'qa-team-flake-fixer-triage' || 'qa-team-flake-fixer' }}"
        self.assertIn(triage, fix, "a release run is triage only, so it runs on the agent that has no write tool; every other fix session runs on the lead")
        self.assertEqual(revise, sorted("agent: qa-team-flake-fixer" if line == triage else line for line in fix),
                         "a revise session needs the same workspace, agent, vault, renewed bearer, timeout and log setting as a fix session on main")
        pick = session_lines("flake-autopilot.yaml", "  select:\n", "  rerun:\n")
        own = lambda lines: [line for line in lines if line.startswith(("agent:", "session-timeout-seconds:"))]  # noqa: E731
        self.assertEqual([line for line in pick if line not in own(pick)], [line for line in fix if line not in own(fix)], "a pick signs in like a fix session")
        self.assertEqual(own(pick), ["agent: qa-team-flake-fixer-picker", 'session-timeout-seconds: "600"'],
                         "a pick runs on the agent without write tools; it reads a ticket and a few files, it gets ten minutes")



class PrFilesTest(unittest.TestCase):
    def test_a_renamed_file_is_named_under_both_of_its_paths(self):
        batch = [{"filename": "e2e/foo.go", "previous_filename": "pkg/foo.go"}, {"filename": "e2e/bar.go"}]
        with mock.patch.object(verify_fix, "gh_api", lambda path: batch):
            self.assertEqual(verify_fix.pr_files("r", 1), ["e2e/foo.go", "pkg/foo.go", "e2e/bar.go"])


class SuitesGinkgoNeverRanTest(unittest.TestCase):
    def test_a_feature_run_with_unrelated_failures_and_suites_ginkgo_never_ran_reads_as_unrelated_only(self):
        """vcluster-pro feature runs carry suites Ginkgo never ran after the first failing suite; those are not suite
        failures, so a run whose fixed spec passed and whose only failure is another spec is dispatched once more."""
        not_run = {"SuiteSucceeded": False, "SpecReports": [], "SuitePath": "/home/runner/work/vcluster-pro/vcluster-pro/e2e/calico",
                   "SpecialSuiteFailureReasons": ["Suite did not run because prior suites failed and --keep-going is not set"]}
        report = [{"SuiteDescription": "S", "SuiteSucceeded": False, "SpecReports": [
            {"LeafNodeType": "It", "State": "passed", "LeafNodeText": "blocks", "ContainerHierarchyTexts": ["Deletion"]},
            {"LeafNodeType": "It", "State": "failed", "LeafNodeText": "breaks", "ContainerHierarchyTexts": ["Other"],
             "Failure": {"Message": "boom"}}]}, not_run, not_run, not_run]
        with mock.patch.object(verify_fix, "download_report", lambda repo, rid: report):
            failed, suite_failures, passed, note, *_ = verify_fix.report_failures(REPO, 7)
        self.assertEqual((sorted(failed), suite_failures, passed, note), (["Other breaks"], [], 1, ""))
        r = run(1, failed=failed, suite=suite_failures, conclusion="failure", targets={"Deletion blocks": "passed"})
        self.assertTrue(verify_fix.unrelated_only(r))
        self.assertFalse(verify_fix.fix_failed([r]))
        setup_failed = [{**not_run, "SpecialSuiteFailureReasons": ["BeforeSuite failed"]}]
        with mock.patch.object(verify_fix, "download_report", lambda repo, rid: report[:1] + setup_failed):
            failed, suite_failures, *_ = verify_fix.report_failures(REPO, 7)
        r = run(1, failed=failed, suite=suite_failures, conclusion="failure", targets={"Deletion blocks": "passed"})
        self.assertEqual(suite_failures, ["BeforeSuite failed"], "a suite failure of its own still counts")
        self.assertFalse(verify_fix.unrelated_only(r))
        self.assertTrue(verify_fix.fix_failed([r]))


if __name__ == "__main__":
    unittest.main()
