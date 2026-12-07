import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import agent_input  # noqa: E402
from agent_input import build, clean, excerpt_for, is_header, spec_blocks  # noqa: E402

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "agent_input.py")


def outputs_of(path):
    """GITHUB_OUTPUT in the heredoc form the scripts write: name<<MARK ... MARK."""
    values, lines = {}, open(path).read().splitlines()
    i = 0
    while i < len(lines):
        name, marker = lines[i].split("<<", 1)
        end = lines.index(marker, i + 1)
        values[name] = "\n".join(lines[i + 1:end])
        i = end + 1
    return values

# A synthetic job log in the shape ginkgo and the runner print, timestamps and colours included: two sibling
# containers skipped in BeforeEach, a failed spec with a timeline, one whose cleanup failed too, a BeforeAll skip.
with open(os.path.join(os.path.dirname(__file__), "fixtures", "nightly-job-log.txt"), errors="replace") as f:
    REAL_LOG = f.read()
REAL_LINES = [clean(line) for line in REAL_LOG.splitlines()]

DELETION = "Widget Deletion Widget Deletion Prevention Lifecycle should allow deletion after removing all prevention"
NODE_PROFILES = "Label Profiles - Manual joined node convergence removes only the profile's own keys when the profile is cleared, leaving a hand-set label intact"
AZURE = "Auto Scaling with nodes on Cloud B being dynamically created having a ready network should scale a second node once more CPU is needed"
USAGE = "Usage reports Test usage reports captures a new cluster"


class PromptTest(unittest.TestCase):
    def test_the_prompt_names_the_repository(self):
        self.assertIn("loft-enterprise", agent_input.prompt("loft-sh/loft-enterprise"))
        self.assertIn("vcluster-pro ", agent_input.prompt("loft-sh/vcluster-pro"))
        self.assertNotIn("loft-enterprise", agent_input.prompt("loft-sh/vcluster-pro"))


class CleanTest(unittest.TestCase):
    def test_strips_timestamp_and_colors(self):
        self.assertEqual(clean("2026-10-22T01:42:21.6182228Z \x1b[0mhello\x1b[38;5;9m world\x1b[0m  "), "hello world")


class HeaderTest(unittest.TestCase):
    def test_header_matches_with_the_failed_node_marker_at_any_container(self):
        self.assertTrue(is_header("A B [It] c [feature: x, pr]", "A B c"))
        self.assertTrue(is_header("A [BeforeEach] B c", "A B c"))
        self.assertTrue(is_header("A B [It] c  [feature: x]", "A B c "), "a trailing space in the text shows as two spaces before the labels")
        self.assertTrue(is_header("A B [DeferCleanup (All)] c", "A B c"))
        self.assertFalse(is_header("A B [It] c d", "A B c"), "a longer leaf")
        self.assertFalse(is_header("  [FAIL] A B [It] c", "A B c"), "the end-of-run summary line")
        self.assertFalse(is_header("Other B [It] c", "A B c"), "another container with the same leaf")


class RealLogTest(unittest.TestCase):
    def test_a_spec_block_runs_from_its_state_line_to_the_separator(self):
        blocks = spec_blocks(REAL_LINES, DELETION)
        self.assertEqual(len(blocks), 1)
        lines = blocks[0].splitlines()
        self.assertEqual(lines[0], "• [FAILED] [2.198 seconds]")
        self.assertTrue(lines[1].startswith("Widget Deletion Widget Deletion Prevention Lifecycle [It] should allow"))
        self.assertIn("[FAILED] in [It] - /home/runner/work/loft-enterprise/loft-enterprise/e2e/test_features/widgets/widgets.go:239", blocks[0])
        self.assertIn("[FAILED] in [DeferCleanup (All)]", blocks[0], "the cleanup failure sits inside the spec's own block")
        self.assertNotIn("Label Profiles", blocks[0])

    def test_a_before_each_failure_is_found_under_its_own_container_only(self):
        text = excerpt_for(REAL_LINES, AZURE)
        self.assertIn("Auto Scaling with nodes on Cloud B [BeforeEach] being dynamically created", text)
        self.assertIn("scaling.go:222", text)
        self.assertNotIn("scaling.go:111", text, "the Cloud A sibling shares the first words and the leaf")

    def test_a_before_all_failure_is_found(self):
        text = excerpt_for(REAL_LINES, USAGE)
        self.assertTrue(text.splitlines()[1].startswith("Usage reports [BeforeAll] Test usage reports captures"))
        self.assertIn("optional database is not enabled", text)

    def test_summary_and_step_lines_are_never_blocks(self):
        blocks = spec_blocks(REAL_LINES, NODE_PROFILES)
        self.assertEqual(len(blocks), 1)
        self.assertIn("[FAILED] join script exited 1", blocks[0])
        self.assertNotIn("Summarizing", blocks[0])
        self.assertNotIn("[AfterAll] skipped", blocks[0])
        self.assertEqual(excerpt_for(REAL_LINES, "never printed"), "")


class SyntheticLogTest(unittest.TestCase):
    LINES = [
        "• [FAILED] [1.000 seconds]",
        "Metrics reader [It] allows create selves [rbac, pr]",
        "  [FAILED] reader attempt 1",
        "------------------------------",
        "• [FAILED] [1.000 seconds]",
        "Metrics writer [It] allows create selves [rbac, pr]",
        "  [FAILED] writer failed",
        "------------------------------",
        "Metrics reader [It] allows create selves [rbac, pr]",
        "  [FAILED] reader attempt 2",
        "------------------------------",
        "Summarizing 2 Failures:",
        "  [FAIL] Metrics reader [It] allows create selves",
    ]

    def test_a_shared_leaf_text_stays_with_its_container(self):
        text = excerpt_for(self.LINES, "Metrics writer allows create selves")
        self.assertIn("writer failed", text)
        self.assertNotIn("reader", text)

    def test_attempts_are_joined_in_order_and_the_summary_is_not_one(self):
        text = excerpt_for(self.LINES, "Metrics reader allows create selves")
        self.assertEqual(text.count("[next attempt]"), 1)
        self.assertLess(text.index("reader attempt 1"), text.index("reader attempt 2"))
        self.assertNotIn("Summarizing", text)

    def test_secret_shaped_lines_are_redacted_in_the_excerpt(self):
        lines = ["• [FAILED] [1.000 seconds]", "Join [It] boots a node [pr]", "  STEP: kubeadm join --token abcdef.0123456789abcdef",
                 "  echo \"ADMIN_PASSWORD=test>*_[>\"", "------------------------------"]
        text = excerpt_for(lines, "Join boots a node")
        self.assertIn("ADMIN_PASSWORD=[redacted]", text)
        self.assertIn("kubeadm join --token [redacted]", text, "a bootstrap token is caught by its shape, not by an assignment")
        self.assertNotIn("test>*_[>", text)

    def test_long_excerpts_are_truncated(self):
        full = excerpt_for(self.LINES, "Metrics reader allows create selves")
        text = excerpt_for(self.LINES, "Metrics reader allows create selves", limit=40)
        self.assertIn("chars cut ...]", text)
        self.assertTrue(text.startswith(full[:10]) and text.endswith(full[-30:]), "the head and the tail stay, the middle goes")
        self.assertLess(len(text), 80)

    def test_the_input_names_the_roots_a_fix_may_change(self):
        group = {"label": "g", "specs": [{"full_name": "S x", "leaf": "x"}]}
        nightly = {"latest_run": {}, "window": [], "failures": []}
        self.assertEqual(build(group, nightly, "")["test_roots"], ["e2e/"])
        with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_TEST_ROOTS": "e2e/,staging/github.com/loft-sh/vcluster/e2e/"}):
            self.assertEqual(build(group, nightly, "")["test_roots"], ["e2e/", "staging/github.com/loft-sh/vcluster/e2e/"])

    def test_report_entries_share_a_budget_and_keep_their_tails(self):
        entries = [{"name": "pods", "text": "p" * 10}, {"name": "logs", "text": "x" * 900 + "END"}]
        group = {"label": "g", "specs": [{"full_name": "S x", "leaf": "x"}, {"full_name": "S y", "leaf": "y"}]}
        nightly = {"latest_run": {}, "window": [], "failures": [{"full_name": "S x", "report_entries": entries}]}
        with mock.patch.object(agent_input, "MAX_GROUP_EXCERPT_CHARS", 800):
            data = build(group, nightly, "")
        got = data["specs"][0]["report_entries"]
        self.assertEqual(got[0], {"name": "pods", "text": "p" * 10}, "a short entry stays whole")
        self.assertTrue(got[1]["text"].endswith("END") and "chars cut ...]" in got[1]["text"], "the tail is where the failure is")
        self.assertLessEqual(len(got[1]["text"]), 390 + 40, "the long entry gets what the short one left")
        self.assertEqual(data["specs"][1]["report_entries"], [])

    def test_the_excerpt_and_the_entries_share_one_budget_per_spec(self):
        nightly = {"latest_run": {}, "window": [], "failures": [{"full_name": DELETION, "report_entries": [{"name": "logs", "text": "l" * 5000}]}]}
        group = {"label": "g", "specs": [{"full_name": DELETION, "leaf": "x"}]}
        with mock.patch.object(agent_input, "MAX_GROUP_EXCERPT_CHARS", 2000):
            data = build(group, nightly, REAL_LOG)
        spec = data["specs"][0]
        self.assertLessEqual(len(spec["job_log_excerpt"]), 1000 + 40, "with entries present the excerpt takes at most half")
        self.assertLessEqual(len(spec["job_log_excerpt"]) + len(spec["report_entries"][0]["text"]), 2000 + 80, "the lead retypes the input, so the two stay within one budget")
        alone = build(group, {"latest_run": {}, "window": [], "failures": []}, REAL_LOG)["specs"][0]
        self.assertGreater(len(alone["job_log_excerpt"]), 1000, "without entries the excerpt gets the whole budget")

    def test_a_ticket_run_names_its_ticket_and_a_nightly_run_has_none(self):
        group = {"label": "g", "specs": [{"full_name": DELETION, "leaf": "x"}]}
        ticket = {"id": "ENGQA-1392", "url": "https://linear.app/loft/issue/ENGQA-1392", "title": "Flaky: agentless", "description": "Spec: x"}
        self.assertEqual(build(group, {"latest_run": {}, "window": [], "failures": [], "ticket": ticket}, "")["ticket"], ticket)
        self.assertNotIn("ticket", build(group, {"latest_run": {}, "window": [], "failures": []}, ""))

    def test_a_block_with_no_separator_after_it_stops_at_the_raw_bound(self):
        start = next(i for i, line in enumerate(REAL_LINES) if is_header(line, DELETION))
        lines = REAL_LINES[start - 1:start + 3] + ["filler"] * 200
        with mock.patch.object(agent_input, "MAX_RAW_BLOCK_LINES", 50), mock.patch.object(agent_input, "MAX_BLOCK_LINES", 8):
            block = spec_blocks(lines, DELETION)[0].splitlines()
        self.assertEqual(len(block), 9)
        self.assertIn("[... 42 lines cut ...]", block[2], "50 raw lines kept, 8 shown, so 42 went")

    def test_a_long_block_keeps_its_head_and_its_tail(self):
        whole = spec_blocks(REAL_LINES, DELETION)[0].splitlines()
        self.assertGreater(len(whole), 8)
        with mock.patch.object(agent_input, "MAX_BLOCK_LINES", 8):
            capped = spec_blocks(REAL_LINES, DELETION)[0].splitlines()
        self.assertEqual(len(capped), 9)
        self.assertEqual((capped[:2], capped[-6:]), (whole[:2], whole[-6:]), "the last lines carry the failure")
        self.assertIn("lines cut ...]", capped[2])


class BuildTest(unittest.TestCase):
    NIGHTLY = {"repo": "loft-sh/loft-enterprise",
               "latest_run": {"run_id": 1, "url": "https://x/runs/1", "head_sha": "abc", "created_at": "t",
                              "counts": {"failed": 1}, "jobs": [{"job_id": 9, "name": "Run Ginkgo E2E tests"}]},
               "window": [{"run_id": 1, "created_at": "t", "head_sha": "abc", "url": "https://x/runs/1"}]}

    def test_input_carries_run_group_specs_and_excerpts(self):
        group = {"label": "feature: deletion", "filter": "feature: containsAny deletion",
                 "specs": [{"full_name": DELETION, "leaf": "should allow deletion after removing all prevention",
                            "category": "new", "history": ["failed", "passed"]}]}
        data = build(group, self.NIGHTLY, REAL_LOG)
        self.assertEqual(data["nightly_run"]["head_sha"], "abc")
        self.assertEqual(data["group"]["filter"], "feature: containsAny deletion")
        self.assertEqual(data["specs"][0]["category"], "new")
        self.assertIn("[FAILED] in [DeferCleanup (All)]", data["specs"][0]["job_log_excerpt"])
        self.assertEqual(len(data["window"]), 1)

    def test_reruns_travel_with_the_input_or_say_why_they_are_missing(self):
        group = {"label": "a", "specs": [{"full_name": "S x", "leaf": "x"}]}
        empty = {"latest_run": {}, "window": []}
        data = build(group, empty, "", {"hint": "mixed", "runs": [{"n": 1}], "summary": {"S x": ["passed", "failed"]}})
        self.assertEqual(data["reruns"]["hint"], "mixed")
        missing = build(group, empty, "")["reruns"]
        self.assertEqual((missing["hint"], missing["reason"]), ("unavailable", "no rerun result reached this job"))
        skipped = build(group, empty, "", reruns_skipped=True)["reruns"]
        self.assertEqual((skipped["hint"], skipped["reason"]), ("unavailable", "reruns skipped by the dispatch input"))

    def test_the_known_lookup_travels_per_spec_or_says_it_did_not_run(self):
        group = {"label": "a", "specs": [{"full_name": "S x", "leaf": "x"}, {"full_name": "S y", "leaf": "y"}]}
        empty = {"latest_run": {}, "window": []}
        known = {"specs": {"S x": {"issues": [{"id": "ENGAPPS-1221"}], "prs": [], "flags": {"open_issue": "ENGAPPS-1221"},
                                   "errors": ["GitHub search for file 'x': 422"]}}}
        specs = build(group, empty, "", known=known)["specs"]
        self.assertEqual(specs[0]["known"], {"issues": [{"id": "ENGAPPS-1221"}], "prs": [], "flags": {"open_issue": "ENGAPPS-1221"},
                                             "note": "GitHub search for file 'x': 422"})
        self.assertEqual(specs[1]["known"], {"issues": [], "prs": [], "flags": {"linear_failed": True}, "note": "the spec was not looked up"})
        self.assertEqual(build(group, empty, "")["specs"][0]["known"]["note"], "no lookup ran")
        self.assertIn("`known`", agent_input.PROMPT_TEMPLATE)
        self.assertIn("some about the spec itself and some only about its file or its error; `matched` and `flags` say which", agent_input.PROMPT_TEMPLATE)

    def test_a_release_run_names_its_release_gets_no_reruns_and_is_told_to_open_nothing(self):
        release = {"ref": "v5.0.0-rc.7", "branch": "release-5.0", "forked_at": "2026-11-03T20:55:01Z"}
        group = {"label": "a", "specs": [{"full_name": "S x", "leaf": "x"}]}
        nightly = {"latest_run": {"head_sha": "ef76", "release": release}, "window": []}
        data = build(group, nightly, "")
        self.assertEqual(data["release"], release)
        self.assertNotIn("spec", data["group"])
        own = build({**group, "spec": "S x"}, nightly, "")["group"]
        self.assertEqual(own, {"label": "a", "filter": "", "spec": "S x"}, "the report finds a release run's answer by its spec, several share a label")
        named = {"label": "a", "spec": "S x", "specs": [{"full_name": "S x", "leaf": "x", "open_prs": [{"number": 7, "url": "https://x/pull/7", "title": "t"}]}]}
        self.assertEqual(build(named, nightly, "")["specs"][0]["open_prs"], [{"number": 7, "url": "https://x/pull/7", "title": "t"}],
                         "the open pull requests that name the spec reach the fixer as context")
        self.assertEqual((data["reruns"]["hint"], data["reruns"]["reason"]), ("unavailable", "a release run gets no reruns"))
        self.assertNotIn("release", build(group, {"latest_run": {}, "window": []}, ""), "a run on main has none")
        told = agent_input.prompt("loft-sh/loft-enterprise", release)
        self.assertTrue(told.startswith(agent_input.prompt("loft-sh/loft-enterprise")), "the release part comes after the prompt every run gets")
        self.assertIn("A spec of the loft-enterprise nightly e2e run failed.", told)
        self.assertIn("a nightly on `v5.0.0-rc.7` of the `release-5.0` release line", told)
        self.assertIn("Triage only: do not create a branch, push a file, open a pull request or file an issue.", told)
        self.assertIn("put a fix for this failure that already exists on main or on the release branch in `fixed_by` and an issue that already tracks it in `ticket_url`", told,
                      "the report reads the backport state from `fixed_by`")
        self.assertIn("An older pull request for another failure of this spec is context for `reason`, never `fixed_by`.", told,
                      "the report trusts `fixed_by`: an older fix matched by the spec's name once became `the next tag has it`")
        self.assertEqual(agent_input.prompt("loft-sh/loft-enterprise", None), agent_input.prompt("loft-sh/loft-enterprise"))

    def test_a_release_run_says_which_earlier_merged_fixes_its_commit_has(self):
        class Line:
            asked = []

            def fix_state(self, ref):
                self.asked.append(ref)
                return {"state": {"1": "in-run", "2": "needs-backport", "3": "after-run", "4": "unknown"}[str(ref[1])]}
        group = {"label": "a", "specs": [{"full_name": "S x", "leaf": "x"}]}
        prs = [{"number": n, "state": "merged"} for n in (1, 2, 3, 4)] + [{"number": 5, "state": "open"}, {"number": 6, "state": "closed"}]
        known = {"specs": {"S x": {"issues": [], "prs": prs, "flags": {"merged_fix": 2}}}}
        nightly = {"latest_run": {"head_sha": "ef76", "release": {"ref": "release-5.0", "branch": "release-5.0"}}, "window": []}
        got = build(group, nightly, "", known=known, rel=Line())["specs"][0]["known"]["prs"]
        self.assertEqual([p.get("in_release_run") for p in got], [True, False, False, None, None, None],
                         "a fix the run's commit lacks did not fail; one that could not be read says nothing")
        self.assertEqual(Line.asked, [("pr", 1), ("pr", 2), ("pr", 3), ("pr", 4)], "only merged pull requests are looked up")
        self.assertNotIn("in_release_run", build(group, nightly, "", known=known)["specs"][0]["known"]["prs"][0], "a run on main is left as it is")

    def test_no_log_gives_empty_excerpts(self):
        group = {"label": "a", "specs": [{"full_name": "S x", "leaf": "x"}]}
        data = build(group, {"latest_run": {}, "window": []}, "")
        self.assertEqual(data["specs"][0]["job_log_excerpt"], "")

    def test_the_excerpt_budget_is_shared_by_the_group(self):
        group = {"label": "g", "specs": [{"full_name": DELETION}, {"full_name": NODE_PROFILES}]}
        with mock.patch.object(agent_input, "MAX_GROUP_EXCERPT_CHARS", 1000):
            data = build(group, self.NIGHTLY, REAL_LOG)
        for spec in data["specs"]:
            self.assertIn("chars cut ...]", spec["job_log_excerpt"])
            self.assertLessEqual(len(spec["job_log_excerpt"]), 500 + 40)


class ScriptTest(unittest.TestCase):
    def test_outputs_are_single_lines_and_the_input_file_is_written(self):
        group = {"label": "feature: deletion", "filter": "feature: containsAny deletion", "specs": [{"full_name": DELETION, "leaf": "x"}]}
        with tempfile.TemporaryDirectory() as d:
            nightly, log, out, gh_out, known = (os.path.join(d, n) for n in ("n.json", "job.log", "input.json", "out", "known.json"))
            with open(nightly, "w") as f:
                json.dump(BuildTest.NIGHTLY, f)
            with open(log, "w") as f:
                f.write(REAL_LOG)
            with open(known, "w") as f:
                json.dump({"specs": {DELETION: {"issues": [], "prs": [{"number": 7}], "flags": {"open_pr": 7}, "errors": []}}}, f)
            proc = subprocess.run(
                [sys.executable, SCRIPT, "--group-json", json.dumps(group), "--nightly", nightly, "--job-log", log,
                 "--reruns", os.path.join(d, "absent.json"), "--reruns-skipped", "true", "--known", known, "--out", out, "--github-output", gh_out],
                capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            outputs = outputs_of(gh_out)
            self.assertNotIn("{repo}", outputs["prompt"], "the prompt is filled in, never the template")
            with open(out) as f:
                data = json.load(f)
        self.assertEqual(set(outputs), {"schema", "prompt", "input-file"})
        self.assertEqual(json.loads(outputs["schema"])["type"], "object")
        self.assertEqual(outputs["input-file"], out)
        self.assertEqual(data["reruns"]["reason"], "reruns skipped by the dispatch input")
        self.assertIn("[FAILED] in [It]", data["specs"][0]["job_log_excerpt"])
        self.assertEqual(data["specs"][0]["known"]["flags"], {"open_pr": 7})

    def test_the_script_sends_a_release_run_the_triage_only_prompt(self):
        group = {"label": "a", "filter": "a", "specs": [{"full_name": "S x", "leaf": "x"}]}
        release = {"ref": "v5.0.0-rc.7", "branch": "release-5.0", "forked_at": "2026-11-03T20:55:01Z"}
        with tempfile.TemporaryDirectory() as d:
            nightly, log, out, gh_out = (os.path.join(d, n) for n in ("nightly.json", "job.log", "agent-input.json", "gh-out"))
            open(log, "w").close()
            for run, wanted in (({"head_sha": "ef76", "release": release}, True), ({"head_sha": "ef76"}, False)):
                with open(nightly, "w") as f:
                    json.dump({"repo": "loft-sh/loft-enterprise", "latest_run": run, "window": []}, f)
                open(gh_out, "w").close()
                proc = subprocess.run([sys.executable, SCRIPT, "--group-json", json.dumps(group), "--nightly", nightly, "--job-log", log, "--out", out,
                                       "--github-output", gh_out], capture_output=True, text=True)
                self.assertEqual(proc.returncode, 0, proc.stderr)
                prompt = outputs_of(gh_out)["prompt"]
                self.assertEqual("Triage only: do not create a branch, push a file, open a pull request or file an issue." in prompt, wanted)
                with open(out) as f:
                    self.assertEqual(json.load(f).get("release"), release if wanted else None)

    def test_a_cut_or_missing_known_json_reads_as_a_lookup_that_never_reached_the_specs(self):
        group = {"label": "feature: deletion", "filter": "", "specs": [{"full_name": DELETION, "leaf": "x"}]}
        with tempfile.TemporaryDirectory() as d:
            nightly, log, out, gh_out, known = (os.path.join(d, n) for n in ("n.json", "job.log", "input.json", "out", "known.json"))
            with open(nightly, "w") as f:
                json.dump(BuildTest.NIGHTLY, f)
            with open(log, "w") as f:
                f.write(REAL_LOG)
            argv = [sys.executable, SCRIPT, "--group-json", json.dumps(group), "--nightly", nightly, "--job-log", log,
                    "--reruns", os.path.join(d, "absent.json"), "--reruns-skipped", "true", "--known", known, "--out", out, "--github-output", gh_out]
            with open(known, "w") as f:
                f.write('{"specs": {"Virtual Cluster')
            cut = subprocess.run(argv, capture_output=True, text=True)
            self.assertEqual(cut.returncode, 0, cut.stderr)
            with open(out) as f:
                after_cut = json.load(f)
            os.unlink(known)  # the lookup step was killed before its first checkpoint: no file at all
            missing = subprocess.run(argv, capture_output=True, text=True)
            self.assertEqual(missing.returncode, 0, missing.stderr)
            with open(out) as f:
                after_missing = json.load(f)
        self.assertEqual(after_cut["specs"][0]["known"], {"issues": [], "prs": [], "flags": {"linear_failed": True}, "note": "the spec was not looked up"},
                         "the fixer carries on and hears that the lookup was unavailable")
        self.assertIn("::warning::known.json could not be read", cut.stderr)
        self.assertEqual(after_missing["specs"][0]["known"]["flags"], {"linear_failed": True}, "a missing file is a failed lookup too, not an untracked spec")
        self.assertIn("::warning::known.json is missing", missing.stderr)

    def test_a_failed_log_fetch_degrades_to_empty_excerpts(self):
        group = {"label": "feature: deletion", "filter": "", "specs": [{"full_name": DELETION, "leaf": "x"}]}
        with tempfile.TemporaryDirectory() as d:
            nightly, out = os.path.join(d, "n.json"), os.path.join(d, "input.json")
            with open(nightly, "w") as f:
                json.dump(BuildTest.NIGHTLY, f)
            stub = os.path.join(d, "gh")
            with open(stub, "w") as f:
                f.write("#!/bin/sh\necho 'HTTP 410: job logs expired' >&2\nexit 1\n")
            os.chmod(stub, 0o755)
            proc = subprocess.run([sys.executable, SCRIPT, "--group-json", json.dumps(group), "--nightly", nightly, "--out", out],
                                  capture_output=True, text=True, env={**os.environ, "PATH": d + os.pathsep + os.environ["PATH"]})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(out) as f:
                data = json.load(f)
        self.assertEqual(data["specs"][0]["job_log_excerpt"], "")
        self.assertIn("::warning::job log unavailable", proc.stderr)
        self.assertIn("HTTP 410: job logs expired", proc.stderr, "gh's own error text reaches the warning")


if __name__ == "__main__":
    unittest.main()
