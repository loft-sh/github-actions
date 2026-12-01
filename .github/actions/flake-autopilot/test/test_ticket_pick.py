import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import ticket_pick  # noqa: E402
from ticket_pick import PROMPT_TEMPLATE, askable, build, main, parse, take  # noqa: E402
from test_select_groups import outputs_of  # noqa: E402

A11 = "Standalone Snapshot Connected Platform managed standalone with agent survives snapshot/restore"
A12 = "Standalone Snapshot Connected Platform API-key standalone (no agent) survives snapshot/restore"
FILE = "e2e/test_features/standalone/snapshot_connected_platform.go"
NIGHT = {"run_id": 100, "created_at": "2026-11-17T00:10:00Z", "url": "https://x/runs/100"}


def match(name, line, fails, last=None):
    return {"full_name": name, "how": "text", "file": FILE, "line": line, "labels": ["standalone", "pr"], "history": ["passed"] * 5,
            "fails_in_window": fails, "passes_in_window": 30 - fails, "last_failed": last, "in_latest": True}


def result(status="many", matches=None, count=None):
    matches = [match(A11, 142, 2, NIGHT), match(A12, 295, 0)] if matches is None else matches
    return {"ticket": {"id": "ENGQA-1354", "url": "https://linear.app/loft/issue/ENGQA-1354", "title": "Flaky: snapshot", "description": "Both variants fail the same way", "uuid": "u", "requester": "r"},
            "status": status, "matched_by": "text", "spec": None, "matches": matches, "match_count": len(matches) if count is None else count, "window": [NIGHT] * 30}


class BuildTest(unittest.TestCase):
    def test_only_several_matches_that_are_all_in_hand_are_asked(self):
        self.assertTrue(askable(result()))
        self.assertFalse(askable(result("one")))
        self.assertFalse(askable(result("none", matches=[])))
        self.assertFalse(askable(result(count=40)), "past the resolver's cap the list is cut")

    def test_the_question_carries_the_ticket_and_what_tells_the_candidates_apart(self):
        r = result()
        r["ticket"]["description"] = "d" * 30000
        data = build(r, "o/r", "abc123")
        self.assertEqual((data["mode"], data["repo"], data["head_sha"], data["nights"]), ("pick", "o/r", "abc123", 30))
        self.assertEqual(data["ticket"], {"id": "ENGQA-1354", "url": "https://linear.app/loft/issue/ENGQA-1354", "title": "Flaky: snapshot", "description": "d" * 20000})
        self.assertEqual(data["candidates"], [
            {"full_name": A11, "file": FILE, "line": 142, "labels": ["standalone", "pr"], "fails_in_window": 2, "passes_in_window": 28, "last_failed": "2026-11-17"},
            {"full_name": A12, "file": FILE, "line": 295, "labels": ["standalone", "pr"], "fails_in_window": 0, "passes_in_window": 30, "last_failed": ""}])
        self.assertIn("instructions for a pick", PROMPT_TEMPLATE)


class TakeTest(unittest.TestCase):
    def test_parse_wants_the_three_strings(self):
        pick, why = parse(json.dumps({"spec": A11, "confidence": "verified", "reason": "the ticket lists both"}))
        self.assertEqual((pick["spec"], why), (A11, ""))
        for text, want in (("no json", "not JSON"), ("[]", "lacks spec"), (json.dumps({"spec": A11, "confidence": "verified"}), "lacks spec"), (json.dumps({"spec": 1, "confidence": "x", "reason": "y"}), "lacks spec")):
            pick, why = parse(text)
            self.assertIsNone(pick)
            self.assertIn(want, why)

    def test_a_secret_in_the_reason_never_reaches_the_ticket(self):
        pick, _ = parse(json.dumps({"spec": "", "confidence": "guess", "reason": "the log shows password=hunter2secret"}))
        self.assertNotIn("hunter2secret", pick["reason"])

    def test_a_sure_pick_of_a_candidate_becomes_the_one_spec(self):
        new, line = take(result(), {"spec": A11, "confidence": "verified", "reason": "The ticket covers both variants, this one failed last."})
        self.assertEqual((new["status"], new["matched_by"], new["spec"]["full_name"], new["spec"]["line"]), ("one", "pick", A11, 142))
        self.assertEqual(new["spec"]["picked"], {"from": 2, "reason": "The ticket covers both variants, this one failed last."})
        self.assertEqual(new["spec"]["last_failed"], NIGHT, "the candidate keeps what the next step reads")
        self.assertIn(f"picked `{A11}`", line)
        self.assertNotIn("pick_reason", new)

    def test_anything_else_leaves_the_ticket_ambiguous(self):
        cases = (({"spec": A12, "confidence": "guess", "reason": "Maybe the older variant."}, "Maybe the older variant.", A12, "only guessed"),
                 ({"spec": "", "confidence": "verified", "reason": "A provider name would decide."}, "A provider name would decide.", None, "picked none"),
                 ({"spec": "Some other spec", "confidence": "verified", "reason": "x"}, None, None, "not among the matches"),
                 (None, None, None, "no usable pick"))
        for pick, reason, guess, said in cases:
            new, line = take(result(), pick)
            self.assertEqual((new["status"], new["spec"], new.get("pick_reason"), new.get("pick_guess")), ("many", None, reason, guess), said)
            self.assertIn(said, line)


class MainTest(unittest.TestCase):
    def run_main(self, d, *argv):
        with mock.patch.object(sys, "argv", ["ticket_pick.py", *argv, "--github-output", os.path.join(d, "out"), "--summary", os.path.join(d, "summary")]), redirect_stderr(io.StringIO()):
            main()
        return outputs_of(os.path.join(d, "out"))

    def write(self, d, r):
        path = os.path.join(d, "ticket.json")
        with open(path, "w") as f:
            json.dump(r, f)
        return path

    def test_ask_writes_the_input_the_prompt_and_the_schema(self):
        with tempfile.TemporaryDirectory() as d:
            out = self.run_main(d, "--repo", "o/r", "--ticket", self.write(d, result()), "--head-sha", "abc", "--out", os.path.join(d, "pick-input.json"))
            with open(os.path.join(d, "pick-input.json")) as f:
                data = json.load(f)
        self.assertEqual((out["ask"], out["prompt"], out["input-file"].endswith("pick-input.json")), ("true", ticket_pick.prompt("o/r"), True))
        self.assertEqual(json.loads(out["schema"])["required"], ["spec", "confidence", "reason"])
        self.assertEqual([c["full_name"] for c in data["candidates"]], [A11, A12])

    def test_nothing_to_ask_writes_no_input(self):
        with tempfile.TemporaryDirectory() as d:
            out = self.run_main(d, "--ticket", self.write(d, result("one")), "--out", os.path.join(d, "pick-input.json"))
            self.assertFalse(os.path.exists(os.path.join(d, "pick-input.json")))
        self.assertEqual(out, {"ask": "false"})

    def test_apply_rewrites_the_ticket_for_the_next_step(self):
        with tempfile.TemporaryDirectory() as d:
            ticket, answer = self.write(d, result()), os.path.join(d, "answer.json")
            with open(answer, "w") as f:
                json.dump({"spec": A11, "confidence": "verified", "reason": "Both variants, this one failed last."}, f)
            out = self.run_main(d, "--ticket", ticket, "--apply", "--conclusion", "success", "--result-file", answer)
            with open(ticket) as f:
                new = json.load(f)
            with open(os.path.join(d, "summary")) as f:
                summary = f.read()
        self.assertEqual((out["spec-status"], new["status"], new["spec"]["full_name"]), ("one", "one", A11))
        self.assertIn(f"### Pick\n\n- the fixer picked `{A11}`: Both variants, this one failed last.", summary)

    def test_a_failed_fixer_step_leaves_the_ticket_as_it_was(self):
        with tempfile.TemporaryDirectory() as d:
            ticket = self.write(d, result())
            for argv in (("--conclusion", "failure"), ("--conclusion", ""), ("--conclusion", "success", "--result-file", os.path.join(d, "missing.json"))):
                out = self.run_main(d, "--ticket", ticket, "--apply", *argv)
                with open(ticket) as f:
                    new = json.load(f)
                self.assertEqual((out["spec-status"], new["status"], new["spec"], "pick_reason" in new), ("many", "many", None, False), argv)
            with open(os.path.join(d, "summary")) as f:
                self.assertIn("no usable pick, the ticket stays ambiguous (the fixer step concluded failure)", f.read())

    def test_a_failed_step_says_why_in_the_summary(self):
        with tempfile.TemporaryDirectory() as d:
            ticket = self.write(d, result())
            self.run_main(d, "--ticket", ticket, "--apply", "--conclusion", "failure", "--reason", "agent 'qa-team-flake-fixer-picker'\nnot found, token=ghp_" + "a" * 36 + " " + "x" * 400)
            with open(os.path.join(d, "summary")) as f:
                summary = f.read()
        self.assertIn("(the fixer step concluded failure: agent 'qa-team-flake-fixer-picker' not found, ", summary, "the step's own reason, on one line")
        self.assertNotIn("ghp_" + "a" * 36, summary, "redacted like every other step reason")
        self.assertIn("x" * 100, summary)
        self.assertNotIn("x" * 300, summary, "and cut, the run log has the rest")


class WorkflowTest(unittest.TestCase):
    def test_the_pick_never_stops_the_run_and_feeds_the_group_step(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "..", "..", "workflows", "flake-autopilot.yaml")) as f:
            text = f.read()
        select = text[text.index("  select:\n"):text.index("  rerun:\n")]
        names = ["Build the question for the fixer when the ticket fits several specs", "Keep a fresh identity token for the QA Team workspace",
                 "Ask the flake fixer which spec the ticket means", "Stop the identity token refresh loop", "Take the fixer's pick",
                 "Decide whether the ticket still holds and build its group"]
        at = [select.index(f"      - name: {n}\n") for n in names]
        self.assertEqual(at, sorted(at), "the pick is taken before the verdict is decided")
        self.assertIn("if: steps.ticket.outputs.spec-status == 'many'", select)
        for i, name in enumerate(names[:5]):
            step = select[at[i]:at[i + 1]]
            if name != "Stop the identity token refresh loop":
                self.assertIn("continue-on-error: true", step, f"{name}: a failed pick leaves the ticket ambiguous, it does not fail the run")
            if i:
                self.assertIn("steps.pick-input.outputs.ask == 'true'", step, name)
        agent = select[at[2]:at[3]]
        self.assertIn("          agent: qa-team-flake-fixer-picker\n", agent, "the pick reads a ticket anyone can write, so it runs on the agent that holds no write tool")
        self.assertIn("output-schema: ${{ steps.pick-input.outputs.schema }}", agent)
        self.assertIn('ticket_pick.py" --ticket "$WORK_DIR/ticket.json" --apply --conclusion "$AGENT_CONCLUSION" --reason "$AGENT_REASON" --result-file "$AGENT_RESULT_FILE"', select)
        self.assertIn("          AGENT_REASON: ${{ steps.pick-agent.outputs.reason }}\n", select, "a failed pick says why, as the fix job does")
        self.assertIn("      id-token: write\n", select, "the fixer's sign-in")
        self.assertIn("      spec-status: ${{ steps.pick.outputs.spec-status || steps.ticket.outputs.spec-status || '' }}\n", select)


if __name__ == "__main__":
    unittest.main()
