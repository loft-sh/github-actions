import json
import os
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from ticket_verdict import final_verdict, write_summary  # noqa: E402
from test_select_groups import outputs_of  # noqa: E402

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "ticket_verdict.py")
NAME = "Alpha does the thing"


def groups(verdict="quiet", reason="no failure in the last 30 nightlies, 30 passes", repeat=2, **extra):
    return {"ticket": {"id": "ENGQA-1", "url": "https://linear.app/loft/issue/ENGQA-1"}, "spec": {"full_name": NAME},
            "verdict": dict({"verdict": verdict, "reason": reason}, **extra),
            "selected": [{"label": "feature: alpha", "filter": "feature: containsAny alpha", "reruns": 2, "repeat": repeat, "specs": [{"full_name": NAME}]}] if verdict in ("quiet", "active") else []}


def reruns(states, hint, head_sha="abcdef1234567890"):
    runs = [{"n": i + 1, "id": 500 + i, "url": f"https://x/runs/{500 + i}", "status": "completed", "conclusion": "success" if st == "passed" else "failure", "specs": {NAME: st}, "other_failures": []} for i, st in enumerate(states)]
    return {"group": "feature: alpha", "filter": "feature: containsAny alpha", "head_sha": head_sha, "runs": runs, "summary": {NAME: list(states)}, "hint": hint, "reason": "no failure in the window"}


class FinalVerdictTest(unittest.TestCase):
    def test_lane_exclusion_is_carried_to_ticket_evidence(self):
        excluded = {"name": NAME, "label": "nodetype:real-nodes"}
        data = {"head_sha": "abcdef1234567890", "runs": [], "summary": {}, "hint": "unavailable",
                "reason_code": "lane_excluded", "lane_exclusions": [excluded],
                "reason": "not rerun: nightly-only lane nodetype:real-nodes"}
        v = final_verdict(groups(), data)
        self.assertEqual(v["verdict"], "quiet")
        self.assertEqual(v["evidence"]["reason_code"], "lane_excluded")
        self.assertEqual(v["evidence"]["lane_exclusions"], [excluded])
        self.assertIn("nodetype:real-nodes", v["reason"])

    def test_partial_evidence_does_not_close_a_ticket_for_a_skipped_target(self):
        for count in range(1, 4):
            eligible = "Alpha eligible"
            data = {"head_sha": "abcdef1234567890", "hint": "unavailable",
                    "reason": "not rerun: lane only", "lane_exclusions": [{"name": NAME, "label": "lane"}],
                    "summary": {eligible: ["passed"] * count},
                    "runs": [{"n": i + 1, "specs": {eligible: "passed"}} for i in range(count)]}
            g = groups(matches=[NAME, eligible], spec=None)
            g["selected"][0].update(specs=[{"full_name": NAME}, {"full_name": eligible}], reruns=count)
            v = final_verdict(g, data)
            self.assertNotEqual(v["verdict"], "outdated")
            self.assertEqual(v["evidence"]["passed"], count)

    def test_quiet_with_green_evidence_is_outdated(self):
        v = final_verdict(groups(), reruns(["passed", "passed"], "intermittent"))
        self.assertEqual((v["verdict"], v["meaning"]), ("outdated", "the ticket can close"))
        self.assertEqual(v["reason"], "no failure in the last 30 nightlies, 30 passes; all 2 evidence runs at `abcdef123456` passed, 3 passes each")
        self.assertEqual((v["evidence"]["passed"], v["evidence"]["failed"], v["evidence"]["passes_per_run"], v["ticket"]["id"], v["spec"]["full_name"]), (2, 0, 3, "ENGQA-1", NAME))

    def test_a_ticket_that_fits_several_specs_closes_only_when_every_one_passed_every_run(self):
        names = [NAME, "Alpha does more"]
        g = dict(groups(matches=names), spec=None)
        g["selected"][0]["specs"] = [{"full_name": n} for n in names]
        def runs(second):
            return {"head_sha": "abcdef1234567890", "hint": "intermittent", "reason": "", "summary": {NAME: ["passed", "passed"], "Alpha does more": ["passed", second]},
                    "runs": [{"n": 1, "specs": {NAME: "passed", "Alpha does more": "passed"}}, {"n": 2, "specs": {NAME: "passed", "Alpha does more": second}}]}
        v = final_verdict(g, runs("passed"))
        self.assertEqual(v["verdict"], "outdated")
        self.assertIn("all 4 evidence runs at `abcdef123456` passed", v["reason"], "2 runs of 2 specs")
        v = final_verdict(g, runs("failed"))
        self.assertEqual(v["verdict"], "active")
        self.assertIn("failed in 1 of 4 evidence runs", v["reason"])
        self.assertEqual(final_verdict(g, runs("not-run"))["verdict"], "quiet", "a spec with no result keeps the ticket open")

    def test_quiet_with_a_red_evidence_run_is_active(self):
        v = final_verdict(groups(), reruns(["passed", "failed"], "mixed"))
        self.assertEqual((v["verdict"], v["meaning"]), ("active", "the test still fails"))
        self.assertIn("; failed in 1 of 2 evidence runs at `abcdef123456`", v["reason"])
        self.assertEqual(final_verdict(groups(), reruns(["failed", "not-run"], "consistent"))["verdict"], "active", "one red run is enough to call it active")

    def test_quiet_with_one_run_lost_or_skipped_stays_quiet(self):
        for other in ("not-run", "skipped", "no-report", "absent"):
            v = final_verdict(groups(), reruns(["passed", other], "intermittent"))
            self.assertEqual((v["verdict"], v["meaning"]), ("quiet", "no evidence either way"), other)
            self.assertIn("; the evidence is incomplete, 1 of 2 runs passed and the rest gave no result", v["reason"])
        one = reruns(["passed", "passed"], "intermittent")
        one["runs"].pop()
        one["summary"][NAME] = ["passed"]
        self.assertEqual(final_verdict(groups(), one)["verdict"], "quiet", "a run missing from the summary is not a pass")

    def test_quiet_with_every_run_red_is_active(self):
        v = final_verdict(groups(), reruns(["failed", "failed"], "consistent"))
        self.assertEqual((v["verdict"], v["reason"]), ("active", "no failure in the last 30 nightlies, 30 passes; failed in 2 of 2 evidence runs at `abcdef123456`"))

    def test_quiet_without_evidence_stays_quiet(self):
        v = final_verdict(groups(), reruns([], "unavailable"))
        self.assertEqual((v["verdict"], v["meaning"]), ("quiet", "no evidence either way"))
        self.assertEqual(v["reason"], "no failure in the last 30 nightlies, 30 passes; the evidence is incomplete, 0 of 2 runs passed and the rest gave no result (no failure in the window)")
        self.assertEqual(final_verdict(groups(), None)["verdict"], "quiet")

    def test_active_keeps_its_verdict_and_notes_the_reruns(self):
        v = final_verdict(groups("active", "failed 1 of the last 30 nightlies, last on 2026-11-18", repeat=0), reruns(["failed", "passed"], "mixed"))
        self.assertEqual((v["verdict"], v["reason"]), ("active", "failed 1 of the last 30 nightlies, last on 2026-11-18; reruns at `abcdef123456`: mixed"))
        v = final_verdict(groups("active", "failed 1 of the last 30 nightlies", repeat=0), {"hint": "not-needed", "runs": [], "summary": {}, "head_sha": "x"})
        self.assertEqual(v["reason"], "failed 1 of the last 30 nightlies")

    def test_a_quiet_spec_without_a_filter_keeps_the_reason_it_had_no_run(self):
        g = groups()
        g["selected"][0].update(reruns=0, repeat=0, filter="")
        v = final_verdict(g, {"hint": "not-needed", "reason": "no label filter to run it with: the spec carries only tier or environment labels", "runs": [], "summary": {}, "head_sha": "x"})
        self.assertEqual((v["verdict"], v["reason"]), ("quiet", "no failure in the last 30 nightlies, 30 passes; no evidence run, no label filter to run it with: the spec carries only tier or environment labels"))

    def test_decided_verdicts_stand(self):
        for verdict in ("gone", "fixed", "in-flight", "ambiguous", "not-found", "not-running"):
            v = final_verdict(groups(verdict, "why", pr={"number": 7, "url": "https://x/pull/7"}), reruns(["passed"], "intermittent"))
            self.assertEqual((v["verdict"], v["reason"], v["pr"]["number"]), (verdict, "why", 7))
        v = final_verdict(groups("not-running", "the nightly does not run it"), None)
        self.assertEqual((v["verdict"], v["meaning"], v["evidence"]), ("not-running", "the nightly does not run the test, a person decides whether it should", None))

    def test_summary(self):
        v = final_verdict(groups(), reruns(["passed", "failed"], "mixed"))
        with tempfile.TemporaryDirectory() as d:
            write_summary(os.path.join(d, "s.md"), v)
            with open(os.path.join(d, "s.md")) as f:
                text = f.read()
        self.assertIn("### Verdict for [ENGQA-1](https://linear.app/loft/issue/ENGQA-1): **active**", text)
        self.assertIn("- Meaning: the test still fails", text)
        self.assertIn(f"- Spec: {NAME}", text)
        self.assertIn("- Evidence run 1: [500](https://x/runs/500), success: thing: passed", text)
        self.assertIn("- Evidence run 2: [501](https://x/runs/501), failure: thing: failed", text)

    def test_main_reads_the_first_rerun_artifact(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "flake-autopilot-reruns-0"))
            with open(os.path.join(d, "groups.json"), "w") as f:
                json.dump(groups(), f)
            with open(os.path.join(d, "flake-autopilot-reruns-0", "reruns.json"), "w") as f:
                json.dump(reruns(["passed", "passed"], "intermittent"), f)
            res = subprocess.run([sys.executable, SCRIPT, "--groups", os.path.join(d, "groups.json"), "--reruns-dir", d, "--out", os.path.join(d, "verdict.json"), "--github-output", os.path.join(d, "out"), "--summary", os.path.join(d, "s.md")], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            with open(os.path.join(d, "verdict.json")) as f:
                self.assertEqual(json.load(f)["verdict"], "outdated")
            self.assertEqual(outputs_of(os.path.join(d, "out"))["verdict"], "outdated")
            self.assertIn("ENGQA-1 is outdated", res.stderr)
            res = subprocess.run([sys.executable, SCRIPT, "--groups", os.path.join(d, "groups.json"), "--reruns-dir", os.path.join(d, "nothing"), "--out", os.path.join(d, "v2.json")], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            with open(os.path.join(d, "v2.json")) as f:
                self.assertEqual(json.load(f)["verdict"], "quiet")


if __name__ == "__main__":
    unittest.main()
