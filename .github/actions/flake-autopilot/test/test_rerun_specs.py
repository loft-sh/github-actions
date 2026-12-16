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

import rerun_specs  # noqa: E402
from rerun_specs import arch_of, focus_regex, hint, rerun, slug, wait_for, wait_runs  # noqa: E402

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "rerun_specs.py")
GROUP = {"label": "feature: deletion", "filter": "feature: containsAny deletion",
         "specs": [{"full_name": "Deletion Prevention allows deletion after removing prevention",
                    "leaf": "allows deletion after removing prevention", "containers": ["Deletion", "Prevention"],
                    "suite": "vCluster Platform E2E Suite",
                    "container_specs": ["Deletion Prevention blocks deletion", "Deletion Prevention allows deletion after removing prevention"]}]}
NIGHTLY = {"latest_run": {"head_sha": "abc123def456", "run_id": 99}}


def listed(run_id, marker, status="completed", conclusion="success"):
    return {"id": run_id, "display_title": f"Flake autopilot rerun {marker} (feature: containsAny deletion)",
            "status": status, "conclusion": conclusion, "html_url": f"https://x/runs/{run_id}"}


class ReadRetryTest(unittest.TestCase):
    def test_a_read_survives_one_server_error_and_a_write_is_never_repeated(self):
        import collect_nightly
        calls, slept = [], []

        def run(cmd, **kw):
            calls.append(cmd)
            if len(calls) == 1 or cmd[1:3] == ["pr", "comment"]:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="HTTP 502 Bad Gateway")
            return subprocess.CompletedProcess(cmd, 0, stdout='{"id": 1}', stderr="")
        with mock.patch.object(rerun_specs.subprocess, "run", side_effect=run), mock.patch.object(collect_nightly, "RETRY_SLEEP", slept.append):
            self.assertEqual(rerun_specs.gh_api("repos/o/r"), {"id": 1})
            self.assertEqual((len(calls), slept), (2, [2]), "the read was asked once more after a short pause")
            with self.assertRaises(RuntimeError) as ctx:
                rerun_specs.gh("pr", "comment", "1", "--repo", "o/r", "--body", "x")
        self.assertEqual(len(calls), 3, "a write is not repeated: it may have gone through")
        self.assertIn("gh pr comment 1 failed: HTTP 502", str(ctx.exception))
        self.assertFalse(rerun_specs.reads(("api", "-X", "POST", "repos/o/r/dispatches")), "an api call with a method or a field is a write")
        self.assertFalse(rerun_specs.reads(("api", "repos/o/r/issues/1/labels", "-f", "labels=x")))
        self.assertTrue(rerun_specs.reads(("pr", "diff", "1")) and rerun_specs.reads(("api", "--paginate", "repos/o/r/pulls")))


class HelpersTest(unittest.TestCase):
    def test_slug(self):
        self.assertEqual(slug("managementv1: team"), "managementv1-team")

    def test_focus_is_every_spec_of_the_container_so_ordered_predecessors_run_too(self):
        self.assertEqual(focus_regex(GROUP["specs"]),
                         r"^vCluster\ Platform\ E2E\ Suite\ (?:Deletion\ Prevention\ allows\ deletion\ after\ removing\ prevention|Deletion\ Prevention\ blocks\ deletion)$")
        self.assertEqual(focus_regex([{"full_name": "Old group entry"}]), r"\ (?:Old\ group\ entry)$",
                         "an entry without the list focuses itself; without a suite only the space before the text anchors it")

    def test_the_exact_focus_keeps_sibling_containers_out(self):
        import re
        pattern = re.compile(focus_regex([{"full_name": "DB Connector should create", "suite": "vCluster Platform E2E Suite",
                                           "container_specs": ["DB Connector should create", "DB Connector should delete"]}]))
        # Ginkgo matches "<suite description> <spec text>", never the bare spec text (run 41506539624 matched 0 of 1369).
        self.assertTrue(pattern.search("vCluster Platform E2E Suite DB Connector should delete"))
        self.assertFalse(pattern.search("DB Connector should delete"), "the bare text is not what Ginkgo matches")
        self.assertFalse(pattern.search("vCluster Platform E2E Suite DB Connector Identity should map"))
        self.assertFalse(pattern.search("vCluster Platform E2E Suite DB Connector should create with a proxy"))
        self.assertFalse(pattern.search("vCluster Platform E2E Suite GCP DB Connector should create"))
        self.assertFalse(pattern.search("Other Suite DB Connector should delete"), "the suite description is part of the anchor")

    def test_the_group_built_for_the_agent_keeps_the_suite_anchor(self):
        from select_groups import spec_for_agent
        spec = spec_for_agent({"full_name": "Suite target", "suite": "vCluster Platform E2E Suite", "container_specs": ["Suite target"]})
        self.assertTrue(focus_regex([spec]).startswith(r"^vCluster\ Platform\ E2E\ Suite\ (?:"), focus_regex([spec]))

    def test_the_focus_of_a_beforeall_failure_matches_its_spec(self):
        import re
        # Nightly 49426962882: the BeforeAll of the container failed, and Ginkgo reports it on the container's first It.
        # Rerun 49442925576 printed "Will run 1 of 757 specs" with this focus: the focus was right, the spec skipped itself.
        name = "private-nodes-real-nodes-workload-vcluster workload readiness runs a Deployment and exposes it via a Service"
        pattern = re.compile(focus_regex([{"full_name": name, "suite": "vCluster Pro E2E Suite", "container_specs": [name]}]))
        self.assertTrue(pattern.search("vCluster Pro E2E Suite " + name))

    def test_a_text_with_a_trailing_space_is_focused_as_ginkgo_sees_it(self):
        import re
        spec = {"full_name": "Deletion Prevention allows deletion ", "suite": "vCluster Platform E2E Suite"}
        pattern = re.compile(focus_regex([spec]))
        self.assertTrue(pattern.search("vCluster Platform E2E Suite Deletion Prevention allows deletion "))
        self.assertFalse(pattern.search("vCluster Platform E2E Suite Deletion Prevention allows deletion"))

    def test_a_group_with_repeat_asks_for_the_extra_passes(self):
        calls = []
        with mock.patch("rerun_specs.gh", side_effect=lambda *a: calls.append(a) or ""):
            rerun_specs.dispatch("o/r", "main", dict(GROUP, repeat=2), "abc", "m1")
            rerun_specs.dispatch("o/r", "main", GROUP, "abc", "m2")
        self.assertIn("ginkgo-repeat=2", calls[0])
        self.assertIn("ginkgo-repeat=0", calls[1], "a group without the field runs its specs once, as before")

    def test_the_dispatch_sends_only_the_optional_inputs_the_repositorys_e2e_workflow_has(self):
        calls = []
        with mock.patch("rerun_specs.gh", side_effect=lambda *a: calls.append(a) or ""):
            rerun_specs.dispatch("o/r", "main", dict(GROUP, repeat=2), "abc", "m1", arch="arm64")
            with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_E2E_OPTIONAL_INPUTS": "run-label", "FLAKE_AUTOPILOT_E2E_WORKFLOW": "e2e.yaml"}, clear=False):
                self.assertEqual(rerun_specs.e2e_workflow(), "e2e.yaml")
                rerun_specs.dispatch("o/r", "main", dict(GROUP, repeat=2), "abc", "m2", arch="arm64")
            with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_E2E_OPTIONAL_INPUTS": ""}, clear=False):
                with self.assertRaises(RuntimeError) as refused:
                    rerun_specs.dispatch("o/r", "main", GROUP, "abc", "m3")
        self.assertEqual(str(refused.exception), rerun_specs.NO_RUN_LABEL, "a workflow that cannot name its runs is not dispatched: a dispatch returns no run id to track")
        self.assertEqual(len(calls), 2, "nothing was dispatched for it")
        sent = [[a for a in c if "=" in a] for c in calls]
        self.assertEqual((calls[0][2], calls[1][2]), ("e2e-ginkgo.yaml", "e2e.yaml"), "the e2e workflow file is the repository's")
        for inp in ("ginkgo-repeat=2", "use-license-server=true", "arch=arm64", "compose-with-pr=false"):
            self.assertIn(inp, sent[0], "loft-enterprise's e2e workflow takes them all")
        self.assertEqual([a for a in sent[1] if a.startswith(("ginkgo-repeat=", "use-license-server=", "arch=", "compose-with-pr="))], [], "a repository whose e2e workflow lacks them gets none")
        for inp in ("ginkgo-label=", "ginkgo-focus=", "head-sha=abc", "concurrency-key=m2", "run-label=m2"):
            self.assertTrue(any(a.startswith(inp) for a in sent[1]), inp)
        paths = []
        with mock.patch("rerun_specs.gh_api", side_effect=lambda p: paths.append(p) or {"workflow_runs": []}), \
                mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_E2E_WORKFLOW": "e2e.yaml"}, clear=False):
            rerun_specs.dispatched_runs("o/r", "2026-11-27T00:00:00Z")
        self.assertTrue(paths[0].startswith("repos/o/r/actions/workflows/e2e.yaml/runs"), "the dispatched runs are listed from the repository's e2e workflow")

    def test_the_dispatch_pins_the_nightlys_platform_image_only_where_the_e2e_workflow_takes_it(self):
        calls = []
        digest = "ghcr.io/loft-sh/vcluster-platform@sha256:" + "a" * 64
        with mock.patch("rerun_specs.gh", side_effect=lambda *a: calls.append(a) or ""):
            with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_E2E_OPTIONAL_INPUTS": "compose-with-pr,run-label,platform-image"}, clear=False):
                rerun_specs.dispatch("o/r", "main", GROUP, "abc", "m1", platform_image=digest)
                rerun_specs.dispatch("o/r", "main", GROUP, "abc", "m2")
            rerun_specs.dispatch("o/r", "main", GROUP, "abc", "m3", platform_image=digest)
        sent = [[a for a in c if "=" in a] for c in calls]
        self.assertIn(f"platform-image={digest}", sent[0], "the Pro nightly pins :head to a digest; the rerun tests that build, not whatever head is now")
        self.assertFalse([a for a in sent[1] if a.startswith("platform-image=")], "a nightly that recorded none leaves the e2e workflow its default")
        self.assertFalse([a for a in sent[2] if a.startswith("platform-image=")], "loft-enterprise's e2e workflow takes no platform image")

    def test_a_workflow_without_run_label_degrades_to_unavailable_without_a_dispatch(self):
        group = dict(GROUP, reruns=1, rerun_reason="no evidence yet")
        with tempfile.TemporaryDirectory() as d:
            n, out, stub = (os.path.join(d, name) for name in ("n.json", "r.json", "gh"))
            with open(n, "w") as f:
                json.dump(NIGHTLY, f)
            with open(stub, "w") as f:
                f.write('#!/bin/sh\necho "$@" >> "$0.log"\nexit 0\n')
            os.chmod(stub, 0o755)
            proc = subprocess.run([sys.executable, SCRIPT, "--group-json", json.dumps(group), "--nightly", n, "--out", out], capture_output=True, text=True,
                                  env={**os.environ, "PATH": d + os.pathsep + os.environ["PATH"], "FLAKE_AUTOPILOT_E2E_OPTIONAL_INPUTS": "compose-with-pr"})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(out) as f:
                result = json.load(f)
            self.assertFalse(os.path.exists(stub + ".log"), "no gh call: the run could never be found, so none is started")
        self.assertEqual(result["hint"], "unavailable")
        self.assertIn("run-label", result["reason"])

    def test_arch_comes_from_the_ginkgo_job_labels(self):
        self.assertEqual(arch_of([{"name": "Run Ginkgo E2E tests", "labels": ["large-arm64-8_32-ubuntu2604"]}]), "arm64")
        self.assertEqual(arch_of([{"name": "Build", "labels": ["large-arm64-8_32-ubuntu2604"]}, {"name": "Run Ginkgo E2E tests", "labels": ["large-amd64-8_32-ubuntu2604"]}]), "amd64")
        self.assertEqual(arch_of([{"name": "Run Ginkgo E2E tests", "labels": ["large-8_32"]}]), "amd64", "the legacy large runner was amd64")
        self.assertEqual(arch_of([{"name": "Run Ginkgo E2E tests", "labels": ["ubuntu-latest"]}]), "")
        self.assertEqual(arch_of([{"name": "Run Ginkgo E2E tests"}]), "")
        self.assertEqual(arch_of([]), "")

    def test_the_dispatch_pins_the_arch_only_when_known(self):
        calls = []
        with mock.patch("rerun_specs.gh", side_effect=lambda *a: calls.append(a) or ""):
            rerun_specs.dispatch("o/r", "main", GROUP, "abc", "m1", arch="arm64")
            rerun_specs.dispatch("o/r", "main", GROUP, "abc", "m2")
        self.assertIn("arch=arm64", calls[0])
        self.assertFalse(any(a.startswith("arch=") for a in calls[1]), "without a known arch the workflow default applies, as before")

    def test_main_passes_the_wait_and_the_arch_of_the_nightly(self):
        seen = {}

        def fake_rerun(repo, ref, group, head_sha, run_id, runs, wait_minutes, now=None, arch="", platform_image=""):
            seen.update(wait=wait_minutes, arch=arch, runs=runs, marker=run_id, platform_image=platform_image)
            return {"group": group["label"], "filter": group["filter"], "head_sha": head_sha, "arch": arch, "runs": [], "summary": {}, "hint": "unavailable"}
        with tempfile.TemporaryDirectory() as d:
            nightly = {"latest_run": {"head_sha": "abc", "run_id": 99, "jobs": [{"name": "Run Ginkgo E2E tests", "labels": ["large-arm64-8_32-ubuntu2604"]}],
                                      "platform_image": "ghcr.io/loft-sh/vcluster-platform@sha256:" + "d" * 64}, "rerun_marker": "engqa-1"}
            with open(os.path.join(d, "n.json"), "w") as f:
                json.dump(nightly, f)
            argv = ["rerun_specs.py", "--group-json", json.dumps(dict(GROUP, reruns=2, repeat=1)), "--nightly", os.path.join(d, "n.json"), "--wait-min", "90", "--out", os.path.join(d, "out.json"), "--summary", os.path.join(d, "s.md")]
            with mock.patch("rerun_specs.rerun", side_effect=fake_rerun), mock.patch("sys.argv", argv):
                rerun_specs.main()
            with open(os.path.join(d, "s.md")) as f:
                self.assertIn("at `abc` on arm64", f.read())
        self.assertEqual(seen, {"wait": 120, "arch": "arm64", "runs": 2, "marker": "engqa-1", "platform_image": "ghcr.io/loft-sh/vcluster-platform@sha256:" + "d" * 64},
                         "the reruns get the nightly's arch and Platform build")

    def test_a_repeated_run_gets_more_wait(self):
        self.assertEqual(wait_for(GROUP, 90), 90)
        self.assertEqual(wait_for(dict(GROUP, repeat=1), 90), 120)
        self.assertEqual(wait_for(dict(GROUP, repeat=2), 90), 150)

    def test_hint(self):
        self.assertEqual(hint({"a": ["passed", "passed"]}), "intermittent")
        self.assertEqual(hint({"a": ["failed", "timedout"]}), "consistent")
        self.assertEqual(hint({"a": ["passed", "failed"]}), "mixed")
        self.assertEqual(hint({"a": ["no-report", "not-run"]}), "unavailable")


class RerunReadTest(unittest.TestCase):
    def test_a_damaged_rerun_report_is_no_report_for_that_run_only(self):
        import zipfile
        done = {"workflow_runs": [listed(11, "flake-autopilot-99-feature-deletion-r1"), listed(12, "flake-autopilot-99-feature-deletion-r2")]}
        reports = {11: [{"SuiteSucceeded": True, "SpecReports": [{"LeafNodeType": "It", "ContainerHierarchyTexts": ["Deletion", "Prevention"],
                                                                  "LeafNodeText": "allows deletion after removing prevention", "State": "passed"}]}]}

        def fake_download(repo, run_id):
            if run_id == 12:
                raise zipfile.BadZipFile("truncated")
            return reports[run_id]

        with mock.patch.object(rerun_specs, "gh", lambda *a: ""), \
             mock.patch.object(rerun_specs, "gh_api", lambda p: done), \
             mock.patch.object(rerun_specs, "download_report", fake_download), \
             mock.patch.object(rerun_specs, "FIND_MINUTES", 0), \
             mock.patch.object(rerun_specs.time, "sleep", lambda s: None):
            result = rerun("loft-sh/loft-enterprise", "main", GROUP, "abc123", 99, runs=2, wait_minutes=1)
        self.assertEqual([r["specs"][GROUP["specs"][0]["full_name"]] for r in result["runs"]], ["passed", "no-report"])
        self.assertEqual(result["hint"], "intermittent")

    def test_a_focus_that_matched_no_spec_is_noted(self):
        done = {"workflow_runs": [listed(11, "flake-autopilot-99-feature-deletion-r1", conclusion="failure")]}
        empty = [{"SuiteSucceeded": True, "SpecReports": []}]
        with mock.patch.object(rerun_specs, "gh", lambda *a: ""), \
             mock.patch.object(rerun_specs, "gh_api", lambda p: done), \
             mock.patch.object(rerun_specs, "download_report", lambda repo, run_id: empty), \
             mock.patch.object(rerun_specs, "FIND_MINUTES", 0), \
             mock.patch.object(rerun_specs.time, "sleep", lambda s: None):
            result = rerun("loft-sh/loft-enterprise", "main", GROUP, "abc123", 99, runs=1, wait_minutes=1)
        self.assertEqual(result["hint"], "unavailable")
        self.assertIn("matched no spec", result["note"])

    def test_a_run_still_going_at_the_deadline_is_cancelled(self):
        still_going = {"workflow_runs": [listed(11, "flake-autopilot-99-feature-deletion-r1", status="in_progress", conclusion=None)]}
        calls = []
        with mock.patch.object(rerun_specs, "gh", lambda *a: calls.append(a) or ""), \
             mock.patch.object(rerun_specs, "gh_api", lambda p: still_going), \
             mock.patch.object(rerun_specs, "FIND_MINUTES", 0), \
             mock.patch.object(rerun_specs.time, "sleep", lambda s: None):
            result = rerun("loft-sh/loft-enterprise", "main", GROUP, "abc123", 99, runs=1, wait_minutes=0)
        self.assertEqual(result["runs"][0]["status"], "timeout")
        self.assertIn(("run", "cancel", "11", "--repo", "loft-sh/loft-enterprise"), calls)


class PlanTest(unittest.TestCase):
    def test_a_group_needing_no_reruns_dispatches_nothing(self):
        group = dict(GROUP, reruns=0, rerun_reason="history shows the failure is intermittent")
        with tempfile.TemporaryDirectory() as d:
            n, out, summary = os.path.join(d, "n.json"), os.path.join(d, "r.json"), os.path.join(d, "s.md")
            with open(n, "w") as f:
                json.dump(NIGHTLY, f)
            proc = subprocess.run([sys.executable, SCRIPT, "--group-json", json.dumps(group), "--nightly", n,
                                   "--out", out, "--summary", summary], capture_output=True, text=True,
                                  env={**os.environ, "PATH": "/nonexistent"})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(out) as f:
                result = json.load(f)
            with open(summary) as f:
                self.assertIn("intermittent", f.read())
        self.assertEqual(result["hint"], "not-needed")


class LaneTest(unittest.TestCase):
    REAL_NODES = dict(GROUP, label="workload", filter="workload", reruns=2, rerun_reason="history shows it failing in a row",
                      specs=[dict(GROUP["specs"][0], labels=["Serial", "clustertype:private-nodes", "nodetype:real-nodes", "workload"])])

    def test_the_lane_label_is_read_from_the_setting(self):
        specs = self.REAL_NODES["specs"]
        self.assertEqual(rerun_specs.lane_label(specs), "", "without the setting every group reruns, as before")
        with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_RERUN_SKIP_LABELS": " nodetype:real-nodes , other "}, clear=False):
            self.assertEqual(rerun_specs.lane_label(specs), "nodetype:real-nodes")
            self.assertEqual(rerun_specs.lane_label(GROUP["specs"]), "", "a spec without the label still reruns")

    def test_a_spec_only_the_nightly_can_host_is_not_dispatched_and_says_why(self):
        with tempfile.TemporaryDirectory() as d:
            n, out, summary, stub = (os.path.join(d, name) for name in ("n.json", "r.json", "s.md", "gh"))
            with open(n, "w") as f:
                json.dump(NIGHTLY, f)
            with open(stub, "w") as f:
                f.write('#!/bin/sh\necho "$@" >> "$0.log"\nexit 0\n')
            os.chmod(stub, 0o755)
            proc = subprocess.run([sys.executable, SCRIPT, "--group-json", json.dumps(self.REAL_NODES), "--nightly", n, "--out", out, "--summary", summary],
                                  capture_output=True, text=True,
                                  env={**os.environ, "PATH": d + os.pathsep + os.environ["PATH"], "FLAKE_AUTOPILOT_E2E_WORKFLOW": "e2e.yaml",
                                       "FLAKE_AUTOPILOT_RERUN_SKIP_LABELS": "nodetype:real-nodes"})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertFalse(os.path.exists(stub + ".log"), "no dispatch: the e2e workflow would select the spec, skip it and fail on an empty run")
            with open(out) as f:
                result = json.load(f)
            with open(summary) as f:
                text = f.read()
        self.assertEqual((result["hint"], result["runs"]), ("unavailable", []))
        self.assertIn("not rerun: a spec carries `nodetype:real-nodes`", result["reason"])
        self.assertIn("e2e.yaml would skip it", result["reason"])
        self.assertIn("not rerun", text, "the job summary says why")


class LaneReviewAcceptanceTest(unittest.TestCase):
    LABEL = "nodetype:real-nodes"
    SUITE = "Example Suite"

    def spec(self, name, labels=(), container_specs=None):
        return {"full_name": name, "suite": self.SUITE, "labels": list(labels),
                "container_specs": container_specs or [name]}

    def planned(self, specs, rerun_side_effect=None, runs=2, labels=None):
        group = {"label": "workload", "filter": "workload", "reruns": runs, "specs": specs}
        captured = []

        def fake_rerun(repo, ref, dispatched, sha, marker, count, wait, **kwargs):
            captured.append(dispatched)
            if rerun_side_effect:
                raise RuntimeError(rerun_side_effect)
            states = {s["full_name"]: ["passed"] * count for s in dispatched["specs"]}
            return {"group": dispatched["label"], "filter": dispatched["filter"], "head_sha": sha,
                    "runs": [{"n": 1, "id": 123, "url": "https://example.test/123",
                              "status": "completed", "conclusion": "success",
                              "specs": {n: "passed" for n in states}, "other_failures": []}],
                    "summary": states, "hint": "intermittent"}

        with tempfile.TemporaryDirectory() as d:
            nightly, out = os.path.join(d, "nightly.json"), os.path.join(d, "out.json")
            with open(nightly, "w") as f:
                json.dump(NIGHTLY, f)
            argv = ["rerun_specs", "--group-json", json.dumps(group), "--nightly", nightly, "--out", out]
            with mock.patch.object(sys, "argv", argv), mock.patch.object(rerun_specs, "rerun", side_effect=fake_rerun), \
                 mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_RERUN_SKIP_LABELS": self.LABEL if labels is None else labels}):
                rerun_specs.main()
            with open(out) as f:
                return json.load(f), captured

    def test_eligible_specs_in_a_mixed_group(self):
        blocked = self.spec("Lane target", [self.LABEL])
        eligible = self.spec("Other target", container_specs=["Other setup", "Other target"])
        result, calls = self.planned([blocked, eligible])
        self.assertEqual(len(calls), 1)
        focused = focus_regex(calls[0]["specs"])
        self.assertIsNotNone(re.search(focused, self.SUITE + " Other setup"))
        self.assertIsNotNone(re.search(focused, self.SUITE + " Other target"))
        self.assertIsNone(re.search(focused, self.SUITE + " Lane target"))
        self.assertEqual(result["lane_exclusions"], [{"name": "Lane target", "label": self.LABEL}])
        self.assertEqual(result["hint"], "unavailable", "partial evidence cannot represent a complete group")
        self.assertEqual(result["summary"]["Other target"], ["passed", "passed"])
        self.assertEqual(result["runs"][0]["id"], 123, "partial evidence remains visible")

    def test_partial_evidence_ticket_headline_is_incomplete(self):
        from ticket_verdict import final_verdict
        from linear_ticket import answer
        from test_ticket_verdict import groups

        excluded = self.spec("Lane target", [self.LABEL])
        eligible = self.spec("Other target")
        result, _ = self.planned([excluded, eligible])
        group_data = groups(spec=None, matches=[excluded["full_name"], eligible["full_name"]])
        group_data["selected"][0]["specs"] = [excluded, eligible]
        verdict = final_verdict(group_data, result)
        body, _ = answer(verdict, "", "", "o/r")
        self.assertIn("**The rerun evidence is incomplete, so I could not tell whether the test still fails.**", body)

    def test_all_specs_require_the_nightly_lane(self):
        result, calls = self.planned([self.spec("Lane target", [self.LABEL])])
        self.assertEqual(calls, [])
        self.assertEqual((result["hint"], result["runs"], result["reason_code"]), ("unavailable", [], "lane_excluded"))
        self.assertEqual(result["lane_exclusions"], [{"name": "Lane target", "label": self.LABEL}])
        self.assertIn(self.LABEL, result["reason"])

    def test_mixed_specs_share_an_ordered_container(self):
        shared = ["Ordered lane target", "Ordered eligible target"]
        blocked = self.spec(shared[0], [self.LABEL], shared)
        eligible = self.spec(shared[1], container_specs=shared)
        result, calls = self.planned([blocked, eligible])
        self.assertEqual(calls, [], "selecting the eligible target would also select the excluded predecessor")
        self.assertEqual(result["hint"], "unavailable")
        self.assertIn("Ordered", json.dumps(result))

    def test_equal_spec_names_in_distinct_named_suites_do_not_overlap(self):
        excluded = self.spec("Ordered target", [self.LABEL])
        eligible = self.spec("Ordered target")
        eligible["suite"] = "Other Suite"
        result, calls = self.planned([excluded, eligible])
        self.assertEqual(len(calls), 1)
        focused = focus_regex(calls[0]["specs"])
        self.assertIsNotNone(re.search(focused, "Other Suite Ordered target"))
        self.assertIsNone(re.search(focused, self.SUITE + " Ordered target"))
        self.assertEqual(result["hint"], "unavailable")

    def test_missing_suite_cannot_prove_shared_names_are_safe(self):
        for missing in ("excluded", "eligible"):
            excluded = self.spec("Ordered target", [self.LABEL])
            eligible = self.spec("Ordered target")
            eligible["suite"] = "Other Suite"
            (excluded if missing == "excluded" else eligible).pop("suite")
            result, calls = self.planned([excluded, eligible])
            self.assertEqual(calls, [], f"unknown {missing} suite cannot rule out overlap")
            self.assertEqual(result["hint"], "unavailable")

    def test_a_dispatch_fails(self):
        result, calls = self.planned([self.spec("Eligible")], rerun_side_effect="dispatch failed")
        self.assertEqual(len(calls), 1)
        self.assertEqual(result["hint"], "unavailable")
        self.assertNotEqual(result.get("reason_code"), "lane_excluded")
        self.assertIn("dispatch failed", result["reason"])

    def test_property_mixed_independent_targets_keep_exclusions_and_eligible_focus(self):
        for excluded_count in range(1, 4):
            for eligible_count in range(1, 4):
                with self.subTest(excluded=excluded_count, eligible=eligible_count):
                    excluded = [self.spec(f"Lane {i}", [self.LABEL]) for i in range(excluded_count)]
                    eligible = [self.spec(f"Normal {i}") for i in range(eligible_count)]
                    result, calls = self.planned(excluded + eligible)
                    self.assertEqual({s["full_name"] for s in calls[0]["specs"]}, {s["full_name"] for s in eligible})
                    self.assertEqual({(e["name"], e["label"]) for e in result["lane_exclusions"]},
                                     {(s["full_name"], self.LABEL) for s in excluded})
                    self.assertEqual(result["hint"], "unavailable")

    def test_property_excluded_and_overlapping_groups_never_dispatch_unsafe_targets(self):
        for count in range(1, 4):
            excluded = [self.spec(f"Lane {i}", [self.LABEL]) for i in range(count)]
            result, calls = self.planned(excluded)
            self.assertEqual(calls, [])
            self.assertEqual(len(result["lane_exclusions"]), count)
            for i in range(count):
                names = [f"Lane {i}", f"Dependent {i}"]
                shared = [self.spec(names[0], [self.LABEL], names), self.spec(names[1], container_specs=names)]
                result, calls = self.planned(shared)
                self.assertEqual(calls, [])
                self.assertEqual(result["hint"], "unavailable")

    def test_no_rerun_and_no_setting_keep_existing_behavior(self):
        spec = self.spec("Lane target", [self.LABEL])
        no_plan, calls = self.planned([spec], runs=0)
        self.assertEqual((no_plan["hint"], calls), ("not-needed", []))
        normal, calls = self.planned([spec], labels="")
        self.assertEqual(len(calls), 1)
        self.assertEqual(normal["hint"], "intermittent")


class FailureTest(unittest.TestCase):
    def test_a_refused_dispatch_degrades_to_unavailable_and_exits_zero(self):
        group = dict(GROUP, reruns=1, rerun_reason="no evidence yet")
        with tempfile.TemporaryDirectory() as d:
            n, out = os.path.join(d, "n.json"), os.path.join(d, "r.json")
            with open(n, "w") as f:
                json.dump(NIGHTLY, f)
            stub = os.path.join(d, "gh")
            with open(stub, "w") as f:
                f.write("#!/bin/sh\necho 'HTTP 422: Unexpected inputs provided' >&2\nexit 1\n")
            os.chmod(stub, 0o755)
            proc = subprocess.run([sys.executable, SCRIPT, "--group-json", json.dumps(group), "--nightly", n, "--out", out],
                                  capture_output=True, text=True, env={**os.environ, "PATH": d + os.pathsep + os.environ["PATH"]})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(out) as f:
                result = json.load(f)
        self.assertEqual(result["hint"], "unavailable")
        self.assertIn("HTTP 422", result["reason"])
        self.assertIn("::warning::", proc.stderr)


class RerunFlowTest(unittest.TestCase):
    """Dispatch twice, find both runs by their title marker in one list call, wait, and read each report."""

    def fake_gh(self, *args):
        self.calls.append(args)
        return ""

    def fake_api(self, path):
        self.calls.append(("api", path))
        if "/runs?event=workflow_dispatch" in path:
            return {"workflow_runs": [
                listed(11, "flake-autopilot-99-feature-deletion-r1"),
                listed(12, "flake-autopilot-99-feature-deletion-r2", conclusion="failure"),
                {"id": 13, "display_title": "E2E for PR #8960 (auto-nodes)", "status": "in_progress", "conclusion": None,
                 "html_url": "https://x/runs/13"},
            ]}
        raise AssertionError(f"no per-run call expected: {path}")

    def fake_download(self, repo, run_id):
        state = "passed" if run_id == 11 else "failed"
        return [{"SuiteSucceeded": state == "passed", "SpecialSuiteFailureReasons": [], "SpecReports": [
            {"LeafNodeType": "It", "ContainerHierarchyTexts": ["Deletion", "Prevention"],
             "LeafNodeText": "allows deletion after removing prevention", "State": state,
             "LeafNodeLocation": {"FileName": "e2e/d.go", "LineNumber": 1}, "Failure": None}]}]

    def test_rerun_passes_the_arch_to_every_dispatch_and_records_it(self):
        self.calls = []
        with mock.patch.object(rerun_specs, "gh", self.fake_gh), \
             mock.patch.object(rerun_specs, "gh_api", self.fake_api), \
             mock.patch.object(rerun_specs, "download_report", self.fake_download), \
             mock.patch.object(rerun_specs.time, "sleep", lambda s: None):
            result = rerun("loft-sh/loft-enterprise", "main", GROUP, "abc123", 99, runs=2, wait_minutes=1, arch="arm64")
        dispatches = [c for c in self.calls if c[:2] == ("workflow", "run")]
        self.assertEqual([("arch=arm64" in c) for c in dispatches], [True, True])
        self.assertEqual(result["arch"], "arm64")

    def test_two_runs_one_pass_one_fail_is_mixed(self):
        self.calls = []
        with mock.patch.object(rerun_specs, "gh", self.fake_gh), \
             mock.patch.object(rerun_specs, "gh_api", self.fake_api), \
             mock.patch.object(rerun_specs, "download_report", self.fake_download), \
             mock.patch.object(rerun_specs.time, "sleep", lambda s: None):
            result = rerun("loft-sh/loft-enterprise", "main", GROUP, "abc123", 99, runs=2, wait_minutes=1)
        dispatches = [c for c in self.calls if c[:2] == ("workflow", "run")]
        self.assertEqual(len(dispatches), 2)
        flat = " ".join(dispatches[0])
        self.assertIn("head-sha=abc123", flat)
        self.assertIn("ginkgo-label=feature: containsAny deletion", flat)
        self.assertIn(r"ginkgo-focus=^vCluster\ Platform\ E2E\ Suite\ (?:Deletion\ Prevention\ allows\ deletion\ after\ removing\ prevention|Deletion\ Prevention\ blocks\ deletion)$", flat)
        self.assertIn("run-label=flake-autopilot-99-feature-deletion-r1", flat)
        self.assertIn("concurrency-key=flake-autopilot-99-feature-deletion-r1", flat)
        self.assertIn("compose-with-pr=false", flat)
        self.assertIn("use-license-server=true", flat, "nightly-only hyperscaler specs skip without the license server")
        self.assertEqual(len([c for c in self.calls if c[0] == "api"]), 2, "one list call to find, one to wait")
        self.assertEqual([r["id"] for r in result["runs"]], [11, 12])
        self.assertEqual(result["summary"][GROUP["specs"][0]["full_name"]], ["passed", "failed"])
        self.assertEqual(result["hint"], "mixed")

    def test_run_never_found_is_reported_not_unavailable_crash(self):
        with mock.patch.object(rerun_specs, "gh", lambda *a: ""), \
             mock.patch.object(rerun_specs, "gh_api", lambda p: {"workflow_runs": []}), \
             mock.patch.object(rerun_specs, "FIND_MINUTES", 0), \
             mock.patch.object(rerun_specs.time, "sleep", lambda s: None):
            result = rerun("loft-sh/loft-enterprise", "main", GROUP, "abc123", 99, runs=1, wait_minutes=0)
        self.assertEqual(result["runs"][0]["status"], "not-found")
        self.assertEqual(result["hint"], "unavailable")

    def test_a_run_still_going_at_the_deadline_is_timeout_and_unavailable(self):
        still_going = {"workflow_runs": [listed(11, "flake-autopilot-99-feature-deletion-r1", status="in_progress", conclusion=None)]}
        with mock.patch.object(rerun_specs, "gh", lambda *a: ""), \
             mock.patch.object(rerun_specs, "gh_api", lambda p: still_going), \
             mock.patch.object(rerun_specs.time, "sleep", lambda s: None):
            result = rerun("loft-sh/loft-enterprise", "main", GROUP, "abc123", 99, runs=1, wait_minutes=0)
        self.assertEqual((result["runs"][0]["id"], result["runs"][0]["status"]), (11, "timeout"))
        self.assertEqual(result["runs"][0]["specs"][GROUP["specs"][0]["full_name"]], "not-run")
        self.assertEqual(result["hint"], "unavailable")

    def test_a_failed_predecessor_in_the_container_is_reported(self):
        def report(repo, run_id):
            return [{"SuiteSucceeded": False, "SpecialSuiteFailureReasons": [], "SpecReports": [
                {"LeafNodeType": "It", "ContainerHierarchyTexts": ["Deletion", "Prevention"], "LeafNodeText": "blocks deletion",
                 "State": "failed", "LeafNodeLocation": {}, "Failure": {"Message": "boom"}},
                {"LeafNodeType": "It", "ContainerHierarchyTexts": ["Deletion", "Prevention"],
                 "LeafNodeText": "allows deletion after removing prevention", "State": "skipped", "LeafNodeLocation": {}, "Failure": None},
                {"LeafNodeType": "It", "ContainerHierarchyTexts": ["Other"], "LeafNodeText": "fails too", "State": "failed",
                 "LeafNodeLocation": {}, "Failure": {"Message": "unrelated"}}]}]

        one = {"workflow_runs": [listed(11, "flake-autopilot-99-feature-deletion-r1", conclusion="failure")]}
        with mock.patch.object(rerun_specs, "gh", lambda *a: ""), \
             mock.patch.object(rerun_specs, "gh_api", lambda p: one), \
             mock.patch.object(rerun_specs, "download_report", report), \
             mock.patch.object(rerun_specs.time, "sleep", lambda s: None):
            result = rerun("loft-sh/loft-enterprise", "main", GROUP, "abc123", 99, runs=1, wait_minutes=1)
        self.assertEqual(result["runs"][0]["specs"][GROUP["specs"][0]["full_name"]], "skipped")
        self.assertEqual(result["runs"][0]["other_failures"], ["Deletion Prevention blocks deletion"])
        self.assertEqual(result["hint"], "unavailable")
        self.assertIn("skipped after another spec of its container failed: Deletion Prevention blocks deletion", result["note"])
        with tempfile.TemporaryDirectory() as d:
            rerun_specs.write_summary(os.path.join(d, "s.md"), result)
            with open(os.path.join(d, "s.md")) as f:
                text = f.read()
        self.assertIn("- Note: the target was skipped", text)
        self.assertIn("other failures in the container: 1", text)

    def test_a_spec_that_skips_itself_at_run_time_is_noted_with_its_reason(self):
        message = "real-nodes leg needs EC2 infra (EC2_* env from a cloud lane); skipping outside that lane"

        def report(repo, run_id):
            return [{"SuiteSucceeded": True, "SpecialSuiteFailureReasons": [], "SpecReports": [
                {"LeafNodeType": "It", "ContainerHierarchyTexts": ["Deletion", "Prevention"],
                 "LeafNodeText": "allows deletion after removing prevention", "State": "skipped", "LeafNodeLocation": {},
                 "Failure": {"Message": message, "FailureNodeType": "BeforeAll"}}]}]

        two = {"workflow_runs": [listed(11, "flake-autopilot-99-feature-deletion-r1", conclusion="failure"),
                                 listed(12, "flake-autopilot-99-feature-deletion-r2", conclusion="failure")]}
        with mock.patch.object(rerun_specs, "gh", lambda *a: ""), \
             mock.patch.object(rerun_specs, "gh_api", lambda p: two), \
             mock.patch.object(rerun_specs, "download_report", report), \
             mock.patch.object(rerun_specs.time, "sleep", lambda s: None):
            result = rerun("loft-sh/loft-enterprise", "main", GROUP, "abc123", 99, runs=2, wait_minutes=1)
        name = GROUP["specs"][0]["full_name"]
        self.assertEqual(result["summary"][name], ["skipped", "skipped"])
        self.assertEqual(result["hint"], "unavailable", "a skipped spec is no evidence either way")
        self.assertEqual(result["runs"][0]["skip_reasons"], {name: message})
        self.assertIn("skipped themselves at run time", result["note"])
        self.assertTrue(result["note"].endswith(message), "the reason is named once, not per run")
        self.assertNotIn("matched no spec", result["note"], "the focus did match: Ginkgo selected the spec")

    def test_a_lost_report_download_is_no_report_for_that_run_only(self):
        def download(repo, run_id):
            if run_id == 12:
                raise subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 502")
            return RerunFlowTest.fake_download(self, repo, run_id)

        self.calls = []
        with mock.patch.object(rerun_specs, "gh", self.fake_gh), \
             mock.patch.object(rerun_specs, "gh_api", self.fake_api), \
             mock.patch.object(rerun_specs, "download_report", download), \
             mock.patch.object(rerun_specs.time, "sleep", lambda s: None):
            result = rerun("loft-sh/loft-enterprise", "main", GROUP, "abc123", 99, runs=2, wait_minutes=1)
        self.assertEqual(result["summary"][GROUP["specs"][0]["full_name"]], ["passed", "no-report"])
        self.assertEqual([r["id"] for r in result["runs"]], [11, 12])
        self.assertEqual(result["hint"], "intermittent")

    def test_a_run_missing_from_the_list_is_fetched_by_id(self):
        def api(path):
            if "/runs?event=workflow_dispatch" in path:
                return {"workflow_runs": []}
            self.assertTrue(path.endswith("/actions/runs/11"))
            return {"id": 11, "status": "completed", "conclusion": "success", "html_url": "https://x/runs/11"}

        with mock.patch.object(rerun_specs, "gh_api", api):
            got = wait_runs("loft-sh/loft-enterprise", {1: 11}, "2026-01-01T00:00:00Z", time.time() + 60)
        self.assertEqual(got[1]["conclusion"], "success")


if __name__ == "__main__":
    unittest.main()
