import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import agent_result  # noqa: E402
from agent_result import parse, pr_url_pattern, specs_to_stamp, summary_lines  # noqa: E402

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "agent_result.py")

FACTS = {"headRefName": "flake-fixer/deletion", "author": {"login": "vcluster-qa-bot[bot]"}, "isDraft": True, "state": "OPEN"}
GOOD = {"classification": "flaky", "action_taken": "pr", "escalated": False, "reason": "race",
        "root_cause": "patch without resourceVersion", "pr_url": "https://github.com/loft-sh/loft-enterprise/pull/8968",
        "confidence": "verified", "evidence": ["e2e/test_features/db_connector/db_connector.go:2707"],
        "second_opinion": "agree"}


class ParseTest(unittest.TestCase):
    def test_good_answer(self):
        data, reason = parse(json.dumps(GOOD))
        self.assertEqual(data["classification"], "flaky")
        self.assertEqual(reason, "")

    def test_rejects_non_json_missing_fields_and_bad_enums(self):
        self.assertIsNone(parse("not json")[0])
        self.assertIn("lacks 'reason'", parse(json.dumps({"classification": "flaky", "action_taken": "pr", "escalated": False}))[1])
        self.assertIn("unknown classification", parse(json.dumps({**GOOD, "classification": "rm -rf"}))[1])
        self.assertIn("unknown action_taken", parse(json.dumps({**GOOD, "action_taken": "merge"}))[1])
        self.assertIn("not a boolean", parse(json.dumps({**GOOD, "escalated": "yes"}))[1])
        self.assertIsNone(parse("[1,2]")[0])

    def test_wrong_types_are_refused_or_dropped_never_a_crash(self):
        self.assertIn("unknown classification", parse(json.dumps({**GOOD, "classification": ["flaky"]}))[1])
        self.assertIn("unknown action_taken", parse(json.dumps({**GOOD, "action_taken": {"a": 1}}))[1])
        data, _ = parse(json.dumps({**GOOD, "pr_url": 8968, "ticket_url": ["x"], "fixed_by": 7, "unsure": {"a": 1}, "differs_from_ticket": ["x"]}))
        self.assertEqual((data["pr_url"], data["ticket_url"], data["fixed_by"], data["unsure"], data["differs_from_ticket"]), ("", "", "", "", ""))
        with open(os.path.join(os.path.dirname(agent_result.__file__), "output-schema.json")) as f:
            schema = json.load(f)
        for optional in ("unsure", "differs_from_ticket"):
            self.assertEqual(schema["properties"][optional]["type"], ["string", "null"], f"the fixer may fill {optional}, and need not")
            self.assertNotIn(optional, schema["required"], "an answer from a fixer that does not know the field yet still validates")
        self.assertEqual(parse(json.dumps(GOOD))[0]["fixed_by"], "", "absent is empty, never a KeyError downstream")
        covered = parse(json.dumps({**GOOD, "action_taken": "none", "pr_url": "", "fixed_by": "https://github.com/loft-sh/loft-enterprise/pull/9516"}))[0]
        self.assertIn("- Already covered by: `https://github.com/loft-sh/loft-enterprise/pull/9516`", summary_lines("a", "success", "", covered, None))
        self.assertEqual(parse(json.dumps({**GOOD, "pr_url": None}))[0]["pr_url"], "")

    def test_pr_url_must_be_a_pull_of_this_repo(self):
        pat = pr_url_pattern("loft-sh/loft-enterprise")
        self.assertEqual(pat.match("https://github.com/loft-sh/loft-enterprise/pull/8968").group(1), "8968")
        self.assertIsNone(pat.match("https://github.com/loft-sh/loft-prod/pull/1"))
        self.assertIsNone(pat.match("https://github.com/loft-sh/loft-enterprise/pull/1; rm"))
        self.assertIsNone(pat.match("https://evil.example/loft-sh/loft-enterprise/pull/1"))


class LabelTest(unittest.TestCase):
    def test_only_the_bots_own_open_draft_on_its_branch_prefix_gets_the_label(self):
        calls = []
        with mock.patch.object(agent_result, "pr_facts", lambda repo, n: dict(FACTS)), \
             mock.patch.object(agent_result.subprocess, "run", lambda *a, **k: calls.append(a[0])):
            self.assertTrue(agent_result.label_bot_pr("loft-sh/loft-enterprise", 1, "flake-autopilot"))
        self.assertEqual(calls, [["gh", "pr", "edit", "1", "--repo", "loft-sh/loft-enterprise", "--add-label", "flake-autopilot"]])
        for facts in ({**FACTS, "headRefName": "feature/x"}, {**FACTS, "author": {"login": "anvesh-loft"}}, {**FACTS, "isDraft": False}, {**FACTS, "state": "CLOSED"}, {}):
            with mock.patch.object(agent_result, "pr_facts", lambda repo, n, facts=facts: facts), \
                 mock.patch.object(agent_result.subprocess, "run", lambda *a, **k: self.fail("no gh call expected")):
                self.assertFalse(agent_result.label_bot_pr("loft-sh/loft-enterprise", 1, "flake-autopilot"), facts)


class SummaryTest(unittest.TestCase):
    def test_success_with_pr(self):
        lines = summary_lines("feature: a", "success", "", {**GOOD, "ticket_url": ""}, 8968, "labelled `flake-autopilot`")
        self.assertIn("- Classification: **flaky**, action: **pr**, escalated: false", lines)
        self.assertIn("- PR: https://github.com/loft-sh/loft-enterprise/pull/8968 (labelled `flake-autopilot`)", lines)
        self.assertIn("- Confidence: verified", lines)
        self.assertNotIn("Not sure", "\n".join(lines))
        self.assertIn("- Not sure: The race is a guess.", summary_lines("feature: a", "success", "", {**GOOD, "ticket_url": "", "unsure": "The race is a guess."}, 8968))
        guess = summary_lines("feature: a", "success", "", {**GOOD, "ticket_url": "", "confidence": "guess", "reason": "Decided on the\nexcerpt alone."}, 8968)
        self.assertIn("- Not sure: Decided on the excerpt alone.", guess, "a guess without its own words says its reason, as the Slack line does")
        self.assertIn("- Second opinion: agree", lines)
        self.assertIn("  - e2e/test_features/db_connector/db_connector.go:2707", lines)

    def test_ticket_links_are_shown_only_for_engqa_issues(self):
        ok = summary_lines("a", "success", "", {**GOOD, "pr_url": "", "ticket_url": "https://linear.app/loft/issue/ENGQA-2001/flake-fixer-x"}, None)
        self.assertIn("- Ticket: https://linear.app/loft/issue/ENGQA-2001/flake-fixer-x", ok)
        other = summary_lines("a", "success", "", {**GOOD, "pr_url": "", "ticket_url": "https://linear.app/loft/issue/ENGAPPS-1214/flake-fixer-x"}, None)
        self.assertIn("- Ticket: https://linear.app/loft/issue/ENGAPPS-1214/flake-fixer-x", other, "the fixer files in the owning team now")
        bad = summary_lines("a", "success", "", {**GOOD, "pr_url": "", "ticket_url": "https://evil.example/ENGQA-1"}, None)
        self.assertTrue(any(line.startswith("- Ticket URL returned but not a Linear issue link") for line in bad))

    def test_failed_step_and_unusable_answer(self):
        self.assertIn("- Agent step concluded `failed`: timeout", summary_lines("a", "failed", "timeout", None, None))
        self.assertIn("- Agent answered, but the answer was not usable: bad", summary_lines("a", "success", "bad", None, None))


class ScriptTest(unittest.TestCase):
    def run_script(self, conclusion, result, extra=(), reason="r"):
        with tempfile.TemporaryDirectory() as d:
            rf, summary = os.path.join(d, "r"), os.path.join(d, "s")
            with open(rf, "w") as f:
                f.write(result)
            reason_args = [] if conclusion == "success" else ["--reason", reason]
            proc = subprocess.run(
                [sys.executable, SCRIPT, "--group-label", "feature: a", "--conclusion", conclusion, *reason_args,
                 "--result-file", rf, "--no-label", "--summary", summary, *extra],
                capture_output=True, text=True)
            with open(summary) as f:
                return proc, f.read()

    def test_a_release_run_records_no_pull_request_and_no_ticket_whatever_the_answer_says(self):
        with tempfile.TemporaryDirectory() as d:
            nightly, saved, out = os.path.join(d, "nightly.json"), os.path.join(d, "saved.json"), os.path.join(d, "out")
            with open(nightly, "w") as f:
                json.dump({"latest_run": {"release": {"ref": "v5.0.0-rc.7", "branch": "release-5.0"}}}, f)
            proc, text = self.run_script("success", json.dumps(GOOD), ["--nightly", nightly, "--save", saved, "--github-output", out])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(saved) as f:
                answer = json.load(f)
            self.assertEqual((answer["action_taken"], answer["escalated"], answer["pr_url"], answer["ticket_url"]), ("none", True, "", ""))
            self.assertEqual(answer["guard"], "answered `pr` with https://github.com/loft-sh/loft-enterprise/pull/8968")
            self.assertIn("Release run, triage only: the fixer answered `pr` with https://github.com/loft-sh/loft-enterprise/pull/8968. Recorded as no action", text)
            self.assertNotIn("- PR:", text)
            self.assertIn("pr-number<<", open(out).read())
            self.assertNotIn("8968", open(out).read(), "no pull request number, so no verification starts")
            filed = {**GOOD, "action_taken": "ticket", "pr_url": "", "ticket_url": "https://linear.app/loft/issue/ENGQA-1/x"}
            self.run_script("success", json.dumps(filed), ["--nightly", nightly, "--save", saved])
            with open(saved) as f:
                self.assertEqual(json.load(f)["guard"], "answered `ticket` with https://linear.app/loft/issue/ENGQA-1/x")
            linked = {**GOOD, "action_taken": "none", "pr_url": "", "ticket_url": "https://linear.app/loft/issue/ENGQA-1/x", "fixed_by": "#9500"}
            self.run_script("success", json.dumps(linked), ["--nightly", nightly, "--save", saved])
            with open(saved) as f:
                answer = json.load(f)
            self.assertNotIn("guard", answer, "an answer that opened nothing is kept as it is")
            self.assertEqual((answer["ticket_url"], answer["fixed_by"], answer["escalated"]), ("https://linear.app/loft/issue/ENGQA-1/x", "#9500", False))
            with open(nightly, "w") as f:
                json.dump({"latest_run": {}}, f)
            self.run_script("success", json.dumps(GOOD), ["--nightly", nightly, "--save", saved])
            with open(saved) as f:
                self.assertEqual(json.load(f)["action_taken"], "pr", "a run on main is not guarded")

    def test_a_failed_label_call_is_noted_and_the_summary_still_lands(self):
        with tempfile.TemporaryDirectory() as d:
            stub = os.path.join(d, "gh")
            with open(stub, "w") as f:
                f.write('#!/bin/sh\n[ "$1 $2" = "pr view" ] && { cat "$0.facts"; exit 0; }\n'
                        'echo "HTTP 403: Resource not accessible by integration" >&2\nexit 1\n')
            os.chmod(stub, 0o755)
            with open(stub + ".facts", "w") as f:
                json.dump(FACTS, f)
            rf, summary = os.path.join(d, "r"), os.path.join(d, "s")
            with open(rf, "w") as f:
                f.write(json.dumps(GOOD))
            proc = subprocess.run([sys.executable, SCRIPT, "--group-label", "feature: a", "--conclusion", "success",
                                   "--result-file", rf, "--summary", summary],
                                  capture_output=True, text=True, env={**os.environ, "PATH": d + os.pathsep + os.environ["PATH"]})
            with open(summary) as f:
                text = f.read()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("label step failed: HTTP 403", text)
        self.assertIn("- PR: https://github.com/loft-sh/loft-enterprise/pull/8968", text)

    def test_the_pr_is_stamped_with_the_specs_search_terms_for_its_revisions(self):
        with tempfile.TemporaryDirectory() as d:
            stub, log = os.path.join(d, "gh"), os.path.join(d, "gh.log")
            with open(stub, "w") as f:
                f.write('#!/bin/sh\necho "$@" >> "$0.log"\n[ "$1 $2" = "pr view" ] && [ "$6" = "--json" ] && [ "$7" = "headRefName,author,isDraft,state" ] && { cat "$0.facts"; exit 0; }\n'
                        '[ "$1 $2" = "pr view" ] && { printf "## Spec\\n\\`Deletion blocks\\`\\n"; exit 0; }\n'
                        'for a in "$@"; do case "$p" in --body-file) cp "$a" "$0.body";; esac; p="$a"; done\nexit 0\n')
            os.chmod(stub, 0o755)
            with open(stub + ".facts", "w") as f:
                json.dump(FACTS, f)
            rf, summary, known, inp, nightly = (os.path.join(d, n) for n in ("r", "s", "known.json", "input.json", "nightly.json"))
            with open(rf, "w") as f:
                f.write(json.dumps(GOOD))
            with open(known, "w") as f:
                json.dump({"specs": {"Deletion blocks": {"keys": [{"kind": "name", "term": "Deletion blocks"}, {"kind": "message", "term": "still has finalizers"}]}}}, f)
            with open(inp, "w") as f:  # the group's other spec is not the PR's: the body names one; the agent's message is the cut one
                json.dump({"specs": [{"full_name": "Deletion blocks", "file": "e2e/test_deletion.go", "failure_message": "timed out waiting for the cluster to be gone: still has fin\n[truncated]"},
                                     {"full_name": "Deletion keeps", "file": "e2e/test_deletion.go"}]}, f)
            with open(nightly, "w") as f:  # the nightly's whole failure, with Gomega's wrapping
                json.dump({"failures": [{"full_name": "Deletion blocks", "failure_message": "Timed out after 30.000s.\nThe function passed to Eventually failed at /home/runner/work/x/e2e/x.go:12 with:\n"
                                                                                         "timed out waiting for the cluster to be gone: still has finalizers\nExpected\n    <bool>: false\nto be true"}]}, f)
            proc = subprocess.run([sys.executable, SCRIPT, "--group-label", "feature: a", "--conclusion", "success", "--result-file", rf, "--summary", summary,
                                   "--known", known, "--input", inp, "--nightly", nightly], capture_output=True, text=True, env={**os.environ, "PATH": d + os.pathsep + os.environ["PATH"]})
            with open(summary) as f:
                text = f.read()
            with open(stub + ".body") as f:
                body = f.read()
            with open(stub + ".log") as f:
                calls = f.read().splitlines()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("labelled `flake-autopilot`, search terms stamped", text)
        self.assertTrue(body.startswith("## Spec\n`Deletion blocks`"), body)
        self.assertIn('<!-- flake-autopilot-specs {"v": 2, "specs": [{"full_name": "Deletion blocks", "file": "e2e/test_deletion.go", "keys": [{"kind": "name", "term": "Deletion blocks"}, '
                      '{"kind": "message", "term": "still has finalizers"}], "error": "timed out waiting for the cluster to be gone: still has finalizers", '
                      '"error_sha": "' + hashlib.sha256(b"timed out waiting for the cluster to be gone: still has finalizers").hexdigest() + '"}]} -->', body,
                      "the nightly's terms and its whole failure as the verification reads it, with its digest, not the agent's cut one")
        self.assertNotIn("error_cut", body)
        self.assertNotIn("Deletion keeps", body, "only the specs the PR names under `## Spec` are stamped")
        self.assertEqual([c.split(" --")[0] for c in calls], ["pr view 8968", "pr edit 8968", "pr view 8968", "pr edit 8968"], "the label first, then the body read and written back")

    def test_a_spec_the_nightly_file_does_not_name_keeps_the_agents_cut_copy_without_a_digest(self):
        from known_issues import stamp_specs
        specs = specs_to_stamp([{"full_name": "Deletion blocks", "failure_message": "timed out waiting for the cluster to be gone: still has fin\n[truncated]"},
                                {"full_name": "Deletion keeps", "failure_message": "the pod is still there\n[truncated]"}],
                               {"failures": [{"full_name": "Deletion blocks", "failure_message": "timed out waiting for the cluster to be gone: still has finalizers"}]})
        self.assertEqual([s["failure_message"] for s in specs], ["timed out waiting for the cluster to be gone: still has finalizers", "the pod is still there\n[truncated]"])
        kept = stamp_specs({}, specs)[1]
        self.assertEqual((kept["error"], kept["error_cut"], "error_sha" in kept), ("the pod is still there", True, False), "read without the marker, marked cut, and without a digest")
        self.assertEqual(specs_to_stamp(specs, {})[0]["failure_message"], specs[0]["failure_message"], "no nightly file: every spec keeps what it has")

    def test_the_workflow_hands_the_nightly_file_to_the_stamp(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "..", "..", "workflows", "flake-autopilot.yaml")) as f:
            workflow = f.read()
        self.assertIn('--input "$WORK_DIR/agent-input.json" --ticket "$WORK_DIR/ticket.json" --nightly "$WORK_DIR/nightly.json"', workflow, "the whole failure is stamped, not the agent's cut one")

    def test_a_ticket_runs_pr_is_stamped_with_who_asked_before_anything_else_happens_to_it(self):
        with tempfile.TemporaryDirectory() as d:
            stub = os.path.join(d, "gh")
            with open(stub, "w") as f:
                f.write('#!/bin/sh\necho "$@" >> "$0.log"\n[ "$1 $2" = "pr view" ] && [ "$6" = "--json" ] && [ "$7" = "headRefName,author,isDraft,state" ] && { cat "$0.facts"; exit 0; }\n'
                        '[ "$1 $2" = "pr view" ] && { printf "## Spec\\n\\`Deletion blocks\\`\\n"; exit 0; }\n'
                        'for a in "$@"; do case "$p" in --body-file) cp "$a" "$0.body";; esac; p="$a"; done\nexit 0\n')
            os.chmod(stub, 0o755)
            with open(stub + ".facts", "w") as f:
                json.dump(FACTS, f)
            rf, summary, inp, ticket = (os.path.join(d, n) for n in ("r", "s", "input.json", "ticket.json"))
            with open(rf, "w") as f:
                f.write(json.dumps(GOOD))
            with open(inp, "w") as f:
                json.dump({"specs": [{"full_name": "Deletion blocks", "file": "e2e/test_deletion.go"}]}, f)

            def run(requester, *extra):
                with open(ticket, "w") as f:
                    json.dump({"status": "one", "ticket": {"id": "ENGQA-1", "requester": requester}}, f)
                for leftover in (summary, stub + ".body"):
                    if os.path.exists(leftover):
                        os.remove(leftover)
                proc = subprocess.run([sys.executable, SCRIPT, "--group-label", "feature: a", "--conclusion", "success", "--result-file", rf, "--summary", summary,
                                       "--ticket", ticket, *extra], capture_output=True, text=True, env={**os.environ, "PATH": d + os.pathsep + os.environ["PATH"]})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                return open(summary).read(), open(stub + ".body").read() if os.path.exists(stub + ".body") else ""
            text, body = run("user-1", "--input", inp)
            self.assertIn("labelled `flake-autopilot`, search terms and requester stamped", text)
            self.assertIn("\n<!-- flake-autopilot-requester user-1 -->\n", body)
            self.assertIn("<!-- flake-autopilot-specs ", body, "one edit carries both stamps")
            text, body = run("user-1")
            self.assertIn("labelled `flake-autopilot`, requester stamped", text, "a PR that names no spec of the group still says who asked")
            self.assertTrue(body.endswith("\n\n<!-- flake-autopilot-requester user-1 -->\n"), body)
            for bad in ("", "not an id"):
                text, body = run(bad)
                self.assertNotIn("stamped", text, bad)
                self.assertEqual(body, "", "nothing is written without a plain requester id")

    def test_the_bot_is_known_by_its_exact_login_in_both_spellings(self):
        self.assertTrue(agent_result.bot_draft({**FACTS, "author": {"login": "app/vcluster-qa-bot"}}), "the login as gh pr view spells it")
        self.assertFalse(agent_result.bot_draft({**FACTS, "author": {"login": "vcluster-qa-bot-fan"}}), "a login that contains the app name is not the app")
        self.assertFalse(agent_result.bot_draft({**FACTS, "author": {"login": "vcluster-qa-bot"}}), "the bare name is a different GitHub login")

    def test_a_refused_label_keeps_the_pr_number_from_the_verification(self):
        """The verification starts from the PR number this step outputs: a PR the label step refused must not reach it."""
        with tempfile.TemporaryDirectory() as d:
            stub = os.path.join(d, "gh")
            with open(stub, "w") as f:
                f.write('#!/bin/sh\n[ "$1 $2" = "pr view" ] && { cat "$0.facts"; exit 0; }\nexit 0\n')
            os.chmod(stub, 0o755)
            with open(stub + ".facts", "w") as f:
                json.dump({**FACTS, "author": {"login": "anvesh-loft"}}, f)
            rf, summary, out = (os.path.join(d, n) for n in ("r", "s", "out"))
            with open(rf, "w") as f:
                f.write(json.dumps(GOOD))
            proc = subprocess.run([sys.executable, SCRIPT, "--group-label", "feature: a", "--conclusion", "success", "--result-file", rf, "--summary", summary, "--github-output", out, "--save", os.path.join(d, "saved.json")],
                                  capture_output=True, text=True, env={**os.environ, "PATH": d + os.pathsep + os.environ["PATH"]})
            with open(out) as f:
                written = f.read()
            with open(os.path.join(d, "saved.json")) as f:
                saved = json.load(f)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(written, r"^pr-number<<EOF_[0-9a-f]+\n\nEOF_[0-9a-f]+\n$", "no PR number for a PR the label step refused")
        self.assertEqual((saved["pr_accepted"], saved["pr_rejected"]), (False, "not the bot's open draft on its branch"), "the saved answer says so, for the Slack and Linear reports")

    def test_a_persons_pr_on_the_bot_prefix_is_neither_labelled_nor_stamped(self):
        with tempfile.TemporaryDirectory() as d:
            stub = os.path.join(d, "gh")
            with open(stub, "w") as f:
                f.write('#!/bin/sh\necho "$@" >> "$0.log"\n[ "$1 $2" = "pr view" ] && { cat "$0.facts"; exit 0; }\nexit 0\n')
            os.chmod(stub, 0o755)
            with open(stub + ".facts", "w") as f:
                json.dump({**FACTS, "author": {"login": "anvesh-loft"}}, f)
            rf, summary, inp = (os.path.join(d, n) for n in ("r", "s", "input.json"))
            with open(rf, "w") as f:
                f.write(json.dumps(GOOD))
            with open(inp, "w") as f:
                json.dump({"specs": [{"full_name": "Deletion blocks"}]}, f)
            proc = subprocess.run([sys.executable, SCRIPT, "--group-label", "feature: a", "--conclusion", "success", "--result-file", rf, "--summary", summary, "--input", inp],
                                  capture_output=True, text=True, env={**os.environ, "PATH": d + os.pathsep + os.environ["PATH"]})
            with open(summary) as f:
                text = f.read()
            with open(stub + ".log") as f:
                calls = f.read().splitlines()
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("not the bot's open draft on a `flake-fixer/` branch, left alone", text)
        self.assertEqual([c.split(" --")[0] for c in calls], ["pr view 8968"], "a person's PR on the bot's prefix is read once and never edited")

    def test_success_exits_zero_and_names_the_pr(self):
        proc, summary = self.run_script("success", json.dumps(GOOD))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("feature: a: flaky, pr, PR #8968", proc.stdout)
        self.assertIn("- PR: https://github.com/loft-sh/loft-enterprise/pull/8968", summary)

    def test_failed_step_exits_one_but_still_records(self):
        proc, summary = self.run_script("failed", "")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("- Agent step concluded `failed`: r", summary)

    def test_garbage_answer_exits_one(self):
        proc, summary = self.run_script("success", "I did it!")
        self.assertEqual(proc.returncode, 1)
        self.assertIn("the answer was not usable: result is not JSON", summary)

    def test_success_without_a_result_file_is_recorded_as_unusable(self):
        with tempfile.TemporaryDirectory() as d:
            summary = os.path.join(d, "s")
            proc = subprocess.run([sys.executable, SCRIPT, "--group-label", "a", "--conclusion", "success", "--result-file", "",
                                   "--no-label", "--summary", summary], capture_output=True, text=True)
            with open(summary) as f:
                text = f.read()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("the answer was not usable: ai-step gave no result file", text)

    def test_the_step_reason_is_redacted_before_the_summary_and_stderr(self):
        leak = "agent output does not validate against output-schema: 'abcdef.0123456789abcdef' is not of type 'boolean'"
        proc, summary = self.run_script("failed", "", reason=leak)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("'[redacted]' is not of type 'boolean'", summary)
        self.assertNotIn("0123456789abcdef", summary + proc.stderr + proc.stdout)

    def test_the_answer_is_read_from_the_result_file_and_saved_redacted(self):
        leaky = {**GOOD, "reason": 'the spec printed echo "ADMIN_PASSWORD=Example123!" and failed',
                 "evidence": ["job log: Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123"]}
        with tempfile.TemporaryDirectory() as d:
            rf, save, summary = os.path.join(d, "r"), os.path.join(d, "saved.json"), os.path.join(d, "s")
            with open(rf, "w") as f:
                f.write(json.dumps(leaky))
            proc = subprocess.run(
                [sys.executable, SCRIPT, "--group-label", "a", "--conclusion", "success", "--result-file", rf,
                 "--save", save, "--no-label", "--summary", summary],
                capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(save) as f:
                saved = json.load(f)
            with open(summary) as f:
                text = f.read()
        self.assertEqual(saved["classification"], "flaky", "the saved answer is valid JSON after redaction")
        self.assertEqual(saved["reason"], 'the spec printed echo "ADMIN_PASSWORD=[redacted]" and failed')
        self.assertIn('- Reason: the spec printed echo "ADMIN_PASSWORD=[redacted]" and failed', text)
        self.assertIn("  - job log: Authorization: [redacted]", text)
        self.assertNotIn("Example123", text + proc.stdout + proc.stderr)


class GithubOutputTest(unittest.TestCase):
    def test_pr_number_is_written_for_a_pr_of_this_repository_and_empty_otherwise(self):
        d = tempfile.mkdtemp()
        for answer, want in ((GOOD, "8968"), ({**GOOD, "action_taken": "none", "pr_url": ""}, "")):
            with open(os.path.join(d, "result.json"), "w") as f:
                f.write(json.dumps(answer))
            out = os.path.join(d, "out")
            subprocess.run([sys.executable, SCRIPT, "--group-label", "g", "--conclusion", "success", "--result-file", os.path.join(d, "result.json"),
                            "--no-label", "--github-output", out], check=True, capture_output=True, text=True)
            with open(out) as f:
                self.assertRegex(f.read(), rf"^pr-number<<EOF_[0-9a-f]+\n{want}\nEOF_[0-9a-f]+\n$")
            os.unlink(out)


class WorkflowTest(unittest.TestCase):
    def test_the_answer_reaches_this_script_only_through_the_result_file(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "..", "..", "workflows", "flake-autopilot.yaml")) as f:
            text = f.read()
        self.assertIn('log-output: "false"', text, "ai-step must not print the answer")
        self.assertNotIn("steps.agent.outputs.result }}", text, "a step's env values show in its log")
        self.assertIn('AGENT_RESULT_FILE: ${{ steps.agent.outputs.result-file }}', text)
        for name in ("flake-autopilot.yaml", "flake-autopilot-verify.yaml"):
            with open(os.path.join(os.path.dirname(__file__), "..", "..", "..", "workflows", name)) as f:
                modes = re.findall(r"input-file-mode: (\S+)", f.read())
            self.assertTrue(modes and set(modes) == {"mount"}, f"{name}: every agent step gets agent-input.json as a mounted file only, got {modes}")


if __name__ == "__main__":
    unittest.main()
