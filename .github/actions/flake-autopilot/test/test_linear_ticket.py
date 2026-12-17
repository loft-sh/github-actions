import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import linear_ticket  # noqa: E402
import ticket_spec  # noqa: E402
from test_select_groups import outputs_of  # noqa: E402
from linear_ticket import answer, apply, follow_up, found_fix, last_asked, main, mention, merged, started, to_md  # noqa: E402

NAME = "Alpha does the thing"
RUN = "https://github.com/loft-sh/loft-enterprise/actions/runs/9"
WHO = "https://linear.app/loft/profiles/anvesh.puli"
BY_HAND = "run the [Flake autopilot workflow](https://github.com/o/r/actions/workflows/flake-autopilot.yaml) by hand with `issue-id` `ENGQA-1`"
NIGHT = {"run_id": 100, "created_at": "2026-11-19T00:00:00Z", "url": "https://x/runs/100"}


def spec(history=("passed",) * 30, **extra):
    hist = list(history)
    return dict({"full_name": NAME, "history": hist, "fails_in_window": sum(1 for s in hist if s == "failed"),
                 "passes_in_window": sum(1 for s in hist if s == "passed"), "last_failed": None, "last_ran": NIGHT}, **extra)


def verdict(name, reason="why", state=None, **extra):
    return dict({"verdict": name, "reason": reason, "spec": spec(), "evidence": None,
                 "ticket": {"id": "ENGQA-1", "uuid": "issue-uuid", "url": "https://linear.app/loft/issue/ENGQA-1", "requester": "user-1",
                            "state": state or {"name": "Backlog", "type": "backlog"}}}, **extra)


GREEN = {"head_sha": "91feed73abcdef", "runs": [{"n": 1}, {"n": 2}], "failed": 0, "passed": 2, "passes_per_run": 2, "hint": "not-needed"}


TITLE = "🤖 **Flake fixer report**\n\n"
TEST = f"- **Test:** `{NAME}`\n"
FOOT = f"\n\n---\n[Autopilot run]({RUN}) · cc {WHO}\n"
NO_FIX_HEAD = "**No fix from me. Needs a person to decide what happens next.**\n\n"
NEXT = "\n\n**Next step**\n"


class AnswerTest(unittest.TestCase):
    def test_lane_exclusion_headline_distinguishes_unstarted_reruns(self):
        evidence = {"head_sha": "abc", "runs": [], "failed": 0, "passed": 0, "hint": "unavailable",
                    "reason_code": "lane_excluded", "reason": "not rerun: nightly-only lane nodetype:real-nodes",
                    "lane_exclusions": [{"name": NAME, "label": "nodetype:real-nodes"}]}
        body, state = answer(verdict("quiet", evidence=evidence), WHO, RUN, "o/r")
        headline = body.split("\n\n")[1].lower()
        self.assertIn("not rerun", headline)
        self.assertTrue("nightly" in headline or "lane" in headline, headline)
        self.assertNotIn("did not finish", headline)
        self.assertIsNone(state)

    def test_property_dispatch_failures_and_timeouts_are_not_lane_skips(self):
        for reason in ("rerun failed: HTTP 422", "timed out", "run not found"):
            evidence = {"head_sha": "abc", "runs": [], "failed": 0, "passed": 0,
                        "hint": "unavailable", "reason": reason}
            body, _ = answer(verdict("quiet", evidence=evidence), WHO, RUN, "o/r")
            headline = body.split("\n\n")[1].lower()
            self.assertNotIn("not rerun", headline, reason)
            self.assertIn("did not finish", headline, reason)

    def test_outdated_is_a_headline_labeled_lines_and_a_next_step_and_closes_the_ticket(self):
        body, state = answer(verdict("outdated", evidence=GREEN), WHO, RUN, "o/r")
        self.assertEqual(state, "Canceled")
        self.assertEqual(body, TITLE + "**The test passes again.**\n\n" + TEST + "- **Nightlies:** no failure in the last 30\n"
                               "- **Fresh runs:** 2 of 2 green on main at `91feed73`, 2 passes each\n- **Ticket:** moved to Canceled" + NEXT +
                               f"If it comes back, reopen this ticket and {BY_HAND}." + FOOT)
        fix = {"number": 3, "url": "https://x/pull/3", "merged_at": "2026-11-10T00:00:00Z", "failed_since": 0, "passed_since": 2}
        body = answer(verdict("outdated", evidence=GREEN, attempted_fix=fix), WHO, RUN, "o/r")[0]
        self.assertIn("2 passes each\n- **Earlier fix:** [PR #3](https://x/pull/3), merged 2026-11-10\n- **Ticket:** moved to Canceled" + NEXT, body)

    def test_a_ticket_that_fits_several_quiet_tests_names_every_test_it_ran(self):
        names = [NAME, "Alpha does more"]
        green = dict(GREEN, runs=[{"n": 1, "specs": {NAME: "passed", "Alpha does more": "passed"}}, {"n": 2, "specs": {NAME: "passed", "Alpha does more": "passed"}}], passed=4)
        body, state = answer(verdict("outdated", spec=None, matches=names, evidence=green), WHO, RUN, "o/r")
        self.assertEqual(state, "Canceled")
        self.assertEqual(body, TITLE + "**The tests pass again.**\n\n- **Tests:** the ticket fits 2 tests and none failed in the nightlies, so I ran all of them\n"
                               "- **Fresh runs:** 2 of 2 green on main at `91feed73`, 2 passes each\n- **Ticket:** moved to Canceled\n\n"
                               f"**Tests run**\n`{NAME}`, `Alpha does more`" + NEXT + f"If it comes back, reopen this ticket and {BY_HAND}." + FOOT)
        red = dict(GREEN, runs=[{"n": 1, "specs": {NAME: "passed", "Alpha does more": "failed"}}, {"n": 2, "specs": {NAME: "passed", "Alpha does more": "passed"}}], failed=1, passed=3)
        body, state = answer(verdict("active", spec=None, matches=names, evidence=red), WHO, RUN, "o/r")
        self.assertEqual(state, None)
        self.assertIn("**The test still fails. Needs a person, see the run.**\n\n- **Tests:** the ticket fits 2 tests and none failed in the nightlies, so I ran all of them\n"
                      "- **Fresh runs:** 1 of 2 red on main at `91feed73`\n- **Failed:** `Alpha does more`\n\n", body, "the test that failed is named, and only that one")
        both = dict(red, runs=[{"n": 1, "specs": {NAME: "failed", "Alpha does more": "timedout"}}, {"n": 2, "specs": {NAME: "passed", "Alpha does more": "passed"}}], failed=2, passed=2)
        self.assertIn("- **Fresh runs:** 1 of 2 red on main at `91feed73`\n- **Failed:** `Alpha does more`, `Alpha does the thing`", answer(verdict("active", spec=None, matches=names, evidence=both), WHO, RUN, "o/r")[0],
                      "two tests failing in one run is one red run, not two")
        one = answer(verdict("outdated", evidence=GREEN, matches=[NAME, "Alpha does more"]), WHO, RUN, "o/r")[0]
        self.assertIn("**The test passes again.**\n\n" + TEST, one, "a picked test reads as one test, whatever matched")
        blocks = answer(verdict("outdated", spec=None, matches=names, evidence=green), WHO, RUN, "o/r")[0].rstrip("\n").split("\n\n")
        for block in blocks[2:-1]:
            self.assertRegex(block, r"^(?:- [^\n]+(?:\n- [^\n]+)*|\*\*[^\n*]+\*\*\n[^\n]+)$")

    def test_the_parts_of_a_comment_are_set_apart_by_blank_lines_and_a_rule(self):
        res = {"action_taken": "none", "classification": "bug", "escalated": True, "ticket_url": THIS_TICKET, "root_cause": "The syncer drops the label.", "unsure": "A cluster with the old agent would confirm it."}
        for body in (answer(verdict("outdated", evidence=GREEN), WHO, RUN, "o/r")[0], said(res)[0], answer(verdict("not-covered", spec=None), WHO, RUN, "o/r")[0]):
            blocks = body.rstrip("\n").split("\n\n")
            self.assertEqual((blocks[0], blocks[-1]), ("🤖 **Flake fixer report**", f"---\n[Autopilot run]({RUN}) · cc {WHO}"), "the title on top, the run and the mention below a rule")
            self.assertRegex(blocks[1], r"^\*\*[^\n]+\*\*$", "the second block is one bold line that says what happened")
            for block in blocks[2:-1]:
                self.assertRegex(block, r"^(?:- [^\n]+(?:\n- [^\n]+)*|\*\*[^\n*]+\*\*\n[^\n]+)$", "then one list of labeled lines, and titled paragraphs of one line each")
            self.assertNotIn("\n\n\n", body)
            self.assertTrue(body.startswith("🤖"), "the later replies find the bot's report by its first character")

    def test_gone_closes_the_ticket_and_says_why_and_when_it_was_last_seen(self):
        body, state = answer(verdict("gone", reason="not in the last 3 nightly reports and its file `e2e/a.go` is not at main's head"), WHO, RUN, "o/r")
        self.assertEqual(state, "Canceled")
        self.assertIn(TITLE + "**The test is no longer in the nightly.**\n\n" + TEST, body)
        self.assertIn("- **Why:** not in the last 3 nightly reports and its file `e2e/a.go` is not at main's head\n"
                      "- **Last seen:** [nightly of 2026-11-19](https://x/runs/100)\n- **Ticket:** moved to Canceled" + NEXT +
                      "If it lives on under a new name, add a `Spec:` line with the new name, then " + BY_HAND + "." + FOOT, body)

    def test_no_answer_asks_for_a_second_mention_which_starts_no_run(self):
        cases = (verdict("outdated", evidence=GREEN), verdict("gone"), verdict("not-found", spec=None), verdict("ambiguous", spec=None, matches=["Alpha a", "Alpha b"]),
                 verdict("in-flight", pr={"number": 5, "url": "https://x/pull/5", "title": "fix: alpha"}))
        for v in cases:
            body = answer(v, WHO, RUN, "o/r")[0]
            self.assertIn(NEXT, body, v["verdict"])
            self.assertIn(BY_HAND, body, v["verdict"])
            self.assertNotIn("ention me again", body, f"{v['verdict']}: a second mention on a ticket with a bot session reaches the receiver as a follow-up it drops")
        for requester in ("user-1", "1cbefd64-028d-4961-9749-abb42d0d652b", "", None):
            v = verdict("outdated", evidence=GREEN)
            v["ticket"]["requester"] = requester
            body = answer(v, WHO, RUN, "o/r")[0]
            self.assertIn("by hand with `issue-id` `ENGQA-1`." + FOOT, body)
            self.assertNotIn("requester", body, "the run started by hand finds who asked in the last report, the comment carries no user id")

    def test_fixed_moves_to_released_only_when_the_merge_is_in_the_newest_release(self):
        pr = {"number": 7, "url": "https://x/pull/7", "title": "fix alpha", "merged_at": "2026-11-02T10:00:00Z", "passed_since": 17}
        calls = {"repos/o/r/releases/latest": {"tag_name": "v4.6.0"}, "repos/o/r/pulls/7": {"merge_commit_sha": "abc"}}
        for status, want in (("behind", "Released"), ("identical", "Released"), ("ahead", "Ready for Release"), ("diverged", "Ready for Release")):
            answers = dict(calls, **{"repos/o/r/compare/v4.6.0...abc": {"status": status}})
            with mock.patch.object(linear_ticket, "gh_api", side_effect=lambda p: answers[p]):
                body, state = answer(verdict("fixed", pr=pr), WHO, RUN, "o/r")
            self.assertEqual(state, want, status)
            self.assertIn(f"- **Ticket:** moved to {want}\n", body)
            self.assertEqual("- **Fix:** [PR #7](https://x/pull/7), merged 2026-11-02, released in `v4.6.0`\n" in body, want == "Released", status)
            self.assertNotIn("could not check", body, status)
        self.assertIn(TITLE + "**This is already fixed.**\n\n" + TEST, body)
        self.assertIn("- **Fix:** [PR #7](https://x/pull/7), merged 2026-11-02\n- **Since the fix:** passed 17 nightlies, no failure\n- **Ticket:** moved to Ready for Release" + NEXT + "No action needed." + FOOT, body)
        with mock.patch.object(linear_ticket, "gh_api", side_effect=subprocess.CalledProcessError(1, "gh")), redirect_stderr(io.StringIO()):
            body, state = answer(verdict("fixed", pr=pr), WHO, RUN, "o/r")
        self.assertEqual(state, "Ready for Release", "a failed lookup means not released yet")
        self.assertIn(NEXT + "I could not check whether the fix is in a release yet. Later, " + BY_HAND + " and I check once more." + FOOT, body,
                      "the answer says what it could not check and how to start the check again: by hand, a second mention on a ticket starts no run yet")
        self.assertNotIn("No action needed.", body)

    def test_ready_for_release_moves_on_to_released_although_linear_counts_it_as_completed(self):
        pr = {"number": 7, "url": "https://x/pull/7", "title": "fix alpha", "merged_at": "2026-11-02T10:00:00Z", "passed_since": 17}
        waiting = {"name": "Ready for Release", "type": "completed"}
        answers = {"repos/o/r/releases/latest": {"tag_name": "v4.6.0"}, "repos/o/r/pulls/7": {"merge_commit_sha": "abc"}, "repos/o/r/compare/v4.6.0...abc": {"status": "behind"}}
        with mock.patch.object(linear_ticket, "gh_api", side_effect=lambda p: answers[p]):
            body, state = answer(verdict("fixed", pr=pr, state=waiting), WHO, RUN, "o/r")
        self.assertEqual(state, "Released", "the merge moved it to Ready for Release, a later mention finds the fix released")
        self.assertIn("- **Ticket:** moved to Released\n", body)
        with mock.patch.object(linear_ticket, "gh_api", side_effect=lambda p: dict(answers, **{"repos/o/r/compare/v4.6.0...abc": {"status": "ahead"}})[p]):
            body, state = answer(verdict("fixed", pr=pr, state=waiting), WHO, RUN, "o/r")
        self.assertIsNone(state, "not released yet: it is already where it belongs")
        self.assertNotIn("**Ticket:**", body)
        with mock.patch.object(linear_ticket, "gh_api", side_effect=lambda p: answers[p]):
            for closed in ({"name": "Released", "type": "completed"}, {"name": "Canceled", "type": "canceled"}):
                self.assertIsNone(answer(verdict("fixed", pr=pr, state=closed), WHO, RUN, "o/r")[1], closed["name"])
        self.assertIsNone(answer(verdict("outdated", evidence=GREEN, state=waiting), WHO, RUN, "o/r")[1], "no other move leaves Ready for Release")

    def test_a_closed_ticket_keeps_its_state_and_the_report_does_not_claim_a_move(self):
        for current in ({"name": "Released", "type": "completed"}, {"name": "Canceled", "type": "canceled"}):
            body, state = answer(verdict("outdated", evidence=GREEN, state=current), WHO, RUN, "o/r")
            self.assertIsNone(state)
            self.assertNotIn("**Ticket:**", body)
            self.assertNotIn("moved", body)

    def test_reports_that_leave_the_ticket_open(self):
        failed_twice = "- **Nightlies:** failed 2 of the last 30, last on [2026-11-19](https://x/runs/100)\n"
        cases = {
            "in-flight": (dict(pr={"number": 5, "url": "https://x/pull/5", "title": "fix: alpha"}),
                          "**A fix is already open for this test.**\n\n" + TEST + "- **Nightlies:** no failure in the last 30\n- **PR:** [PR #5](https://x/pull/5) fix: alpha" + NEXT +
                          "The ticket stays open while that PR is open. After it is merged, " + BY_HAND + " and I check once more." + FOOT),
            "active": (dict(spec=spec(["failed", "passed", "failed"] + ["passed"] * 27, last_failed=NIGHT), evidence={"head_sha": "abcdef1234", "runs": [{"specs": {NAME: "failed"}}, {"specs": {NAME: "passed"}}], "failed": 1, "passed": 1, "hint": "intermittent"}),
                       "**The test still fails. Needs a person, see the run.**\n\n" + TEST + failed_twice + "- **Reruns:** at `abcdef12`: intermittent" + FOOT),
            "quiet": (dict(reason="no failure in the last 30 nightlies, 30 passes; the evidence is incomplete, 1 of 2 runs passed and the rest gave no result"),
                      "**The reruns did not finish, so I could not tell whether the test still fails. See the run.**\n\n" + TEST),
            "not-running": (dict(spec=spec(["pending"] * 30)), "**The nightly does not run this test, so I cannot check it. Needs a person.**\n\n" + TEST + "- **Nightlies:** no failure in the last 30\n"
                            "- **Why:** the [nightly of 2026-11-19](https://x/runs/100) reports it pending, marked not to run (`PIt`, `PDescribe` or `Pending`)" + FOOT),
            "ambiguous": (dict(spec=None, matches=[f"Alpha {i}" for i in range(12)]), "**I could not tell which test this ticket is about. 12 tests match:**\n\n- `Alpha 0`\n"),
            "not-found": (dict(spec=None), "**I could not match this ticket to a test in the nightly reports.**" + NEXT + "Add a line `Spec: <full test name>`"),
            "not-covered": (dict(spec=None), "**This ticket is about another repository's test. I only cover the nightly of the repository I run in.**" + FOOT),
        }
        for name, (extra, want) in cases.items():
            body, state = answer(verdict(name, **extra), WHO, RUN, "o/r")
            self.assertIsNone(state, name)
            self.assertIn(TITLE + want, body, name)
            self.assertNotIn("**Ticket:**", body, name)
            self.assertTrue(body.endswith(FOOT), name)
        body = answer(verdict("ambiguous", spec=None, matches=[f"Alpha {i}" for i in range(12)]), WHO, RUN, "o/r")[0]
        self.assertIn("- `Alpha 9`\n- and 2 more" + NEXT + "Add a line `Spec: <full test name>`", body)
        self.assertNotIn("**Test:**", body, "no test is settled yet")
        body = answer(verdict("active", spec=spec(["failed"] + ["passed"] * 29, last_failed=NIGHT), evidence={"head_sha": "abcdef1234", "hint": "not-needed"}), WHO, RUN, "o/r")[0]
        self.assertNotIn("**Reruns:**", body, "no rerun, no rerun line")

    def test_an_open_fix_says_what_state_the_bots_pr_is_in(self):
        pr = {"number": 5, "url": "https://x/pull/5", "title": "test(e2e): alpha", "status": "draft, needs a person. The fixer did not revise after round 2, see the last comment."}
        body, state = answer(verdict("in-flight", pr=pr), WHO, RUN, "o/r")
        self.assertIsNone(state)
        self.assertIn("- **PR:** [PR #5](https://x/pull/5) test(e2e): alpha\n- **PR status:** draft, needs a person. The fixer did not revise after round 2, see the last comment." + NEXT +
                      "The ticket stays open while that PR is open.", body, "a PR that is stuck does not read as a fix on its way")
        self.assertNotIn("PR status", answer(verdict("in-flight", pr={"number": 5, "url": "https://x/pull/5", "title": "fix: alpha"}), WHO, RUN, "o/r")[0])

    def test_a_quiet_spec_that_failed_its_evidence_runs_says_so_instead_of_counting_nightlies(self):
        body = answer(verdict("active", evidence={"head_sha": "abcdef1234", "runs": [{"specs": {NAME: "passed"}}, {"specs": {NAME: "timedout"}}], "failed": 1, "passed": 1, "hint": "mixed"}), WHO, RUN, "o/r")[0]
        self.assertIn("**The test still fails. Needs a person, see the run.**\n\n" + TEST + "- **Nightlies:** no failure in the last 30\n- **Fresh runs:** 1 of 2 red on main at `abcdef12`" + FOOT, body)

    def test_an_earlier_fix_that_did_not_hold_is_named(self):
        fix = {"number": 3, "url": "https://x/pull/3", "merged_at": "2026-11-10T00:00:00Z", "failed_since": 2, "passed_since": 4}
        body = answer(verdict("active", spec=spec(["failed"] + ["passed"] * 29, last_failed=NIGHT), attempted_fix=fix), WHO, RUN, "o/r")[0]
        self.assertIn("- **Earlier fix:** [PR #3](https://x/pull/3), merged 2026-11-10, did not hold" + FOOT, body)

    def test_the_comment_names_the_test_and_not_its_group(self):
        body = answer(verdict("in-flight", spec=spec(labels=["feature: kubectl-shell", "core"]), pr={"number": 5, "url": "u"}), WHO, RUN, "o/r")[0]
        self.assertIn(TEST, body)
        for gone in ("kubectl-shell", "→", "•"):
            self.assertNotIn(gone, body, "a ticket is about one test, the Slack report's group line is not repeated here")

    def test_a_picked_spec_says_how_many_the_ticket_fits_and_why_this_one(self):
        picked = spec(["failed"] + ["passed"] * 29, last_failed=NIGHT, picked={"from": 2, "reason": "The ticket covers both variants, this one failed last."})
        body = answer(verdict("active", spec=picked), WHO, RUN, "o/r", in_progress=True)[0]
        self.assertIn("- **Nightlies:** failed 1 of the last 30, last on [2026-11-19](https://x/runs/100)\n- **Ticket:** moved back to Backlog\n\n"
                      "**Why this test**\nThe ticket fits 2 tests, I picked this one. The ticket covers both variants, this one failed last." + FOOT, body)

    def test_an_ambiguous_ticket_passes_on_what_the_fixer_said(self):
        body = answer(verdict("ambiguous", spec=None, matches=["Alpha a", "Alpha b"], pick_reason="A provider name would decide."), WHO, RUN, "o/r")[0]
        self.assertIn("- `Alpha b`" + NEXT + "A provider name would decide. Add a line `Spec: <full test name>` to the description, then " + BY_HAND + "." + FOOT, body)
        body = answer(verdict("ambiguous", spec=None, matches=["Alpha a", "Alpha b"], pick_reason="Its error matches.", pick_guess="Alpha a"), WHO, RUN, "o/r")[0]
        self.assertIn(NEXT + "My guess is `Alpha a`. Its error matches. Add a line `Spec: <full test name>`", body)

    def test_without_a_mention_the_footer_has_no_cc(self):
        body = answer(verdict("not-covered", spec=None), "", RUN, "o/r")[0]
        self.assertTrue(body.endswith(f"\n\n---\n[Autopilot run]({RUN})\n"), body)


FIX_PR = "https://github.com/o/r/pull/9"
ACTIVE = dict(spec=spec(["failed"] + ["passed"] * 29, last_failed=NIGHT))
FAILED = "- **Nightlies:** failed 1 of the last 30, last on [2026-11-19](https://x/runs/100)\n"
THIS_TICKET = "https://linear.app/loft/issue/ENGQA-1/flaky-alpha"
ELSEWHERE = "https://linear.app/loft/issue/ENGPLAT-5/x"
UNCLEAR = "- **Result:** could be a flaky test or a product bug, I could not tell"


def fixer(result, label="feature: alpha"):
    return [{"label": label, "result": result}]


def said(result, **kwargs):
    return answer(verdict("active", **ACTIVE), WHO, RUN, "o/r", fixer(result), **kwargs)


class FixerAnswerTest(unittest.TestCase):
    def test_a_fix_pr_moves_the_ticket_to_in_review_and_says_what_comes_next(self):
        body, state = said({"action_taken": "pr", "pr_url": FIX_PR, "classification": "flaky", "root_cause": "The spec reads the Service before it is routable."})
        self.assertEqual(state, "In Review")
        self.assertEqual(body, TITLE + "**I opened a fix PR. It is being verified.**\n\n" + TEST + FAILED + "- **Fix:** [PR #9](https://github.com/o/r/pull/9)\n- **Ticket:** moved to In Review\n\n"
                         "**What I found**\nThe spec reads the Service before it is routable." + NEXT + "I reply here when the PR is ready for review or needs a person." + FOOT)

    def test_a_finding_without_a_fix_asks_for_a_person_and_never_calls_the_ticket_already_tracked(self):
        res = {"action_taken": "none", "classification": "bug", "escalated": True, "ticket_url": THIS_TICKET,
               "root_cause": "The platform returns 409 when the instance is still starting. More detail follows."}
        body, state = said(res)
        self.assertIsNone(state)
        self.assertEqual(body, TITLE + NO_FIX_HEAD + TEST + FAILED + "- **Result:** a product bug, not a flaky test\n\n"
                         "**What I found**\nThe platform returns 409 when the instance is still starting. More detail follows." + FOOT,
                         "the cause is whole, and the ticket that asked is not an existing issue")
        self.assertEqual(body.count("Needs a person"), 1)

    def test_a_fix_pr_that_names_the_ticket_is_still_a_fix_pr(self):
        res = {"action_taken": "pr", "pr_url": FIX_PR, "classification": "flaky", "escalated": False, "root_cause": "The spec reads the Service before it is routable.",
               "ticket_url": THIS_TICKET}
        body, state = said(res)
        self.assertEqual(state, "In Review", "the fixer links the ticket it was asked about, and that is not a finding without a fix")
        self.assertIn("- **Fix:** [PR #9](https://github.com/o/r/pull/9)\n", body)
        for gone in ("**Result:**", "already tracked", "No fix from me"):
            self.assertNotIn(gone, body)
        for url in ("https://example.com/pull/9", "", FIX_PR + "/"):
            for linked in (res["ticket_url"], ""):
                body, state = said(dict(res, pr_url=url, ticket_url=linked))
                self.assertIsNone(state, "a PR that is not this repository's, or no URL at all, is no fix PR")
                self.assertIn(NO_FIX_HEAD + TEST + FAILED + "- **Result:** the fixer reported a fix PR, but its link is not usable\n\n"
                              "**What I found**\nThe spec reads the Service before it is routable.", body, "an answer that claims a PR ends in a fix PR or asks for a person")
                self.assertNotIn("already tracked", body, "and the ticket that asked is still not an existing issue")

    def test_a_finding_says_what_would_decide_it_and_who_would_own_it(self):
        res = {"action_taken": "none", "classification": "unclear", "escalated": True, "ticket_url": THIS_TICKET,
               "root_cause": "The instance never reports Ready.", "owner_team": "engplat",
               "reason": "The excerpt ends before the controller logs.\nThe controller pod log of that minute would decide it."}
        found = "\n\n**What I found**\nThe instance never reports Ready."
        body, state = said(res)
        self.assertIsNone(state)
        self.assertIn(FAILED + UNCLEAR + "\n- **Suggested owner:** ENGPLAT" + found +
                      "\n\n**Fixer's reason**\nThe excerpt ends before the controller logs. The controller pod log of that minute would decide it." + FOOT, body)
        long = "First sentence. " + "word " * 300 + "end. Last one."
        body = said(dict(res, reason=long, owner_team="see https://x.example"))[0]
        self.assertIn(FAILED + UNCLEAR + found + "\n\n**Fixer's reason**\nFirst sentence." + FOOT, body, "a very long reason ends with its last whole sentence, and an owner that is no team key is dropped")
        body = said(dict(res, root_cause="", reason="", owner_team=""))[0]
        self.assertIn(FAILED + UNCLEAR + FOOT, body, "nothing is made up when the fixer gave no words")
        body = said(dict(res, unsure="I could not read the controller log. That log would decide it."))[0]
        self.assertIn(found + "\n\n**Not sure**\nI could not read the controller log. That log would decide it." + FOOT, body, "what the fixer is not sure about stands for its reason")
        self.assertNotIn("Fixer's reason", body)

    def test_a_long_doubt_keeps_the_sentence_that_says_what_would_settle_it(self):
        unsure = ("It is not known whether the download-mode install used up most of the 300s budget or vcluster.service hung after it started. "
                  "Infra (a slow GitHub download, or two privileged pods booting at once) is also possible: both failed specs use download mode, while the concurrent A12 spec, "
                  "which ships the same version pre-copied into the pod, passed. "
                  "The install step's duration and the vcluster.service journal from a failing run would settle it, but the test does not capture them when cluster creation fails.")
        cause = ("The standalone vCluster in pod vc-snap-a11-rugltl had not written /var/lib/vcluster/kubeconfig.yaml when the single 300s Create budget ran out, "
                 "even though install-standalone.sh returned success, and why it was late is not visible.")
        self.assertGreater(len(unsure), 500)
        self.assertGreater(len(cause), 160)
        body = said({"action_taken": "none", "classification": "unclear", "escalated": True, "ticket_url": THIS_TICKET, "root_cause": cause, "unsure": unsure})[0]
        self.assertIn(f"\n\n**What I found**\n{cause}\n\n**Not sure**\n{unsure}" + FOOT, body, "neither is cut on a ticket")
        self.assertNotIn("…", body)

    def test_the_question_for_the_owning_team_is_a_paragraph_of_its_own(self):
        res = {"action_taken": "none", "classification": "unclear", "escalated": True, "ticket_url": THIS_TICKET, "owner_team": "ENGCP", "unsure": "The journal would settle it.",
               "reason": "This is rule 5. Question for Control Plane (ENGCP): can install-standalone.sh 0.38.0-rc.3 exit 0 while vcluster.service is not up, for example on a slow download? Owner chosen by the package search."}
        body = said(res)[0]
        self.assertIn("- **Suggested owner:** ENGCP\n\n**Not sure**\nThe journal would settle it.\n\n"
                      "**Open question**\nCan install-standalone.sh 0.38.0-rc.3 exit 0 while vcluster.service is not up, for example on a slow download?" + FOOT, body,
                      "the question is whole, without the lead that names the team again")
        self.assertNotIn("Open question", said(dict(res, escalated=False))[0], "a question mark in the reason of an answer that asks nobody is no question for a person")
        self.assertNotIn("Open question", said(dict(res, reason="The council could not decide whether the wait is long enough."))[0], "only a sentence that ends in a question mark is a question")

    def test_a_failure_that_is_not_the_one_the_ticket_describes_is_said_before_what_the_fixer_found(self):
        res = {"action_taken": "none", "classification": "unclear", "escalated": True, "ticket_url": THIS_TICKET, "root_cause": "The kubeconfig was not written in time.",
               "differs_from_ticket": "This run failed in setup, before any snapshot step.\nThe ticket is about the Deployment that stays at 0/1 after the restore."}
        body = said(res)[0]
        self.assertIn(UNCLEAR + "\n\n**Not this ticket's failure**\nThis run failed in setup, before any snapshot step. The ticket is about the Deployment that stays at 0/1 after the restore.\n\n"
                      "**What I found**\nThe kubeconfig was not written in time." + FOOT, body)
        for empty in ("", None, 7):
            self.assertNotIn("Not this ticket's failure", said(dict(res, differs_from_ticket=empty))[0])
        fix = said({"action_taken": "pr", "pr_url": FIX_PR, "classification": "flaky", "differs_from_ticket": "This run failed in setup."})[0]
        self.assertIn("- **Ticket:** moved to In Review\n\n**Not this ticket's failure**\nThis run failed in setup." + NEXT, fix, "a fix for another failure than the ticket's says so too")

    def test_a_bug_or_an_unclear_result_without_any_issue_link_is_a_finding_on_this_ticket_too(self):
        res = {"action_taken": "none", "classification": "bug", "escalated": False, "ticket_url": "", "owner_team": "ENGCP",
               "root_cause": "The syncer drops the label.", "unsure": "A cluster with the old agent would confirm it."}
        found = "\n- **Suggested owner:** ENGCP\n\n**What I found**\nThe syncer drops the label."
        for cls, words in (("bug", "a product bug, not a flaky test"), ("unclear", "could be a flaky test or a product bug, I could not tell")):
            body = said(dict(res, classification=cls))[0]
            self.assertIn(NO_FIX_HEAD + TEST + FAILED + f"- **Result:** {words}" + found + "\n\n**Not sure**\nA cluster with the old agent would confirm it." + FOOT, body,
                          "the fixer left the ticket link out; the finding still names what would decide it and the owner")
            self.assertNotIn("No action needed.", body)
        elsewhere = said(dict(res, ticket_url="https://linear.app/loft/issue/ENGCP-7/x"))[0]
        self.assertIn("- **Result:** already tracked in [ENGCP-7](https://linear.app/loft/issue/ENGCP-7/x)\n", elsewhere, "another issue that covers it is still named")
        infra = said(dict(res, classification="infra", unsure=""))[0]
        self.assertIn("- **Result:** an infrastructure problem, not the test" + found + FOOT, infra)
        covered = said(dict(res, unsure="", fixed_by="0123abcd4567"))[0]
        self.assertIn("- **Result:** already fixed by [commit 0123abcd45](https://github.com/o/r/commit/0123abcd4567)" + found, covered, "a bug that a commit on main already covers says that, not `a product bug`")
        pending = said(dict(res, unsure="", fixed_by="https://github.com/o/r/pull/12"))[0]
        self.assertIn("- **Result:** a fix is pending in [PR #12](https://github.com/o/r/pull/12)\n", pending)
        for why, asks in (("the fixer asks for a person", dict(escalated=True)), ("the council rejected a fix", dict(reason="fix rejected: the council objected."))):
            body = said(dict(res, unsure="", fixed_by="0123abcd4567", **asks))[0]
            self.assertIn("- **Result:** a product bug, not a flaky test\n", body, f"{why}: the answer does not read as handled")
            self.assertNotIn("already fixed by", body, why)
        self.assertIn("- **Result:** no classification given\n", said(dict(res, classification="other"))[0])

    def test_a_doubt_reaches_the_ticket_on_every_kind_of_fixer_answer(self):
        doubt = {"confidence": "guess", "unsure": "The race is a guess. A run with the controller at debug level would settle it."}
        note = "\n\n**Not sure**\nThe race is a guess. A run with the controller at debug level would settle it."
        body, state = said(dict({"action_taken": "pr", "pr_url": FIX_PR, "classification": "flaky"}, **doubt))
        self.assertEqual(state, "In Review")
        self.assertIn("- **Fix:** [PR #9](https://github.com/o/r/pull/9)\n- **Ticket:** moved to In Review" + note + NEXT, body)
        tracked = {"action_taken": "none", "classification": "flaky", "escalated": False, "ticket_url": ELSEWHERE, "reason": "ENGPLAT-5 covers it."}
        body = said(dict(tracked, **doubt))[0]
        self.assertIn("- **Result:** already tracked in [ENGPLAT-5](https://linear.app/loft/issue/ENGPLAT-5/x)" + note + FOOT, body)
        self.assertNotIn("No action needed.", body, "a doubt is something for the person who asked to read")
        guess = said(dict(tracked, confidence="guess"))[0]
        self.assertIn("\n\n**Not sure**\nENGPLAT-5 covers it." + FOOT, guess, "an answer only marked a guess says so with its reason")
        self.assertNotIn("Fixer's reason", guess)

    def test_other_fixer_answers_ask_for_a_person_once(self):
        other = {"action_taken": "none", "classification": "flaky", "escalated": False, "ticket_url": ELSEWHERE, "reason": "ENGPLAT-5 covers it."}
        body, state = said(other, in_progress=True)
        self.assertEqual(state, "Backlog")
        self.assertEqual(body, TITLE + NO_FIX_HEAD + TEST + FAILED + "- **Result:** already tracked in [ENGPLAT-5](https://linear.app/loft/issue/ENGPLAT-5/x)\n"
                         "- **Ticket:** moved back to Backlog\n\n**Fixer's reason**\nENGPLAT-5 covers it." + FOOT,
                         "a ticket the fixer leaves as it is asks a person, it never says no action is needed")
        filed = said(dict(other, action_taken="ticket", classification="bug", escalated=True))[0]
        self.assertIn(NO_FIX_HEAD + TEST + FAILED + "- **Result:** a product bug, not a flaky test, filed [ENGPLAT-5](https://linear.app/loft/issue/ENGPLAT-5/x)\n", filed, "true also when the fixer filed an issue")
        quoted = said(dict(other, unsure="This needs a person, see the run."))[0]
        self.assertIn("\n\n**Not sure**\nThis needs a person, see the run." + FOOT, quoted)
        for body in (body, filed, quoted, said(dict(other, classification="bug", ticket_url=""))[0], said(None)[0]):
            self.assertEqual((body.count("**No fix from me. Needs a person to decide what happens next.**"), "No action needed." in body, "Next step" in body), (1, False, False))
        self.assertIn(FAILED + "- **Result:** the fixer step failed, see the run" + FOOT, said(None)[0])
        bad_link = said(dict(other, ticket_url="https://example.com/issue/ENGPLAT-5/x"))[0]
        self.assertIn("- **Result:** a flaky test, no fix written\n", bad_link, "a link that is no Linear issue of ours is not named")

    def test_a_fix_pr_with_a_question_for_a_person_is_still_a_fix_pr(self):
        res = {"action_taken": "pr", "pr_url": FIX_PR, "classification": "flaky", "escalated": True, "reason": "Fix ready. Is the 30s limit meant to stay?", "owner_team": "ENGPLAT"}
        body, state = said(res, in_progress=True)
        self.assertEqual(state, "In Review", "the PR is open, whatever the fixer asks next to it")
        self.assertIn("**I opened a fix PR. It is being verified.**\n\n" + TEST + FAILED + "- **Fix:** [PR #9](https://github.com/o/r/pull/9)\n- **Ticket:** moved to In Review\n\n"
                      "**Open question**\nIs the 30s limit meant to stay?" + NEXT + "I reply here when the PR is ready for review or needs a person." + FOOT, body)
        for gone in ("No fix from me", "moved back", "Fixer's reason", "Suggested owner"):
            self.assertNotIn(gone, body, "a comment never says nothing changed next to a fix PR, and the PR needs no other owner")

    def test_several_groups_each_name_their_group(self):
        answers = (fixer({"action_taken": "pr", "pr_url": FIX_PR, "classification": "flaky"}) +
                   fixer({"action_taken": "none", "classification": "bug", "escalated": True, "root_cause": "The syncer drops the label."}, "feature: beta"))
        body, state = answer(verdict("active", **ACTIVE), WHO, RUN, "o/r", answers)
        self.assertEqual(state, "In Review", "one fix PR is enough")
        self.assertIn("- **Group:** feature: alpha\n- **Fix:** [PR #9](https://github.com/o/r/pull/9)\n- **Group:** feature: beta\n- **Result:** a product bug, not a flaky test\n", body)
        self.assertIn("\n\n**What I found (feature: beta)**\nThe syncer drops the label.", body)
        one = said({"action_taken": "pr", "pr_url": FIX_PR, "classification": "flaky", "root_cause": "The spec reads the Service too early."})[0]
        self.assertNotIn("**Group:**", one, "one group needs no name")
        self.assertIn("\n\n**What I found**\nThe spec reads the Service too early.", one)

    def test_without_answers_the_active_line_stays(self):
        body = answer(verdict("active", **ACTIVE), WHO, RUN, "o/r", [])[0]
        self.assertIn("**The test still fails. Needs a person, see the run.**", body)

    def test_to_md(self):
        self.assertEqual(to_md("✅ *argocd* · <https://x/pull/9|PR #9> is ready\n\n• a &lt;b&gt; &amp; c\n\n<!subteam^S01>"),
                         "✅ **argocd** · [PR #9](https://x/pull/9) is ready\n\n• a <b> & c\n")
        self.assertEqual(to_md("needs a person\n@qa-team"), "needs a person\n")


SHA = "0123abcd4567" + "0" * 28
MERGED_AT = "2026-11-09T12:00:00Z"
COVERED = {"action_taken": "none", "classification": "flaky", "escalated": False, "fixed_by": SHA[:12], "confidence": "guess",
           "reason": "Rule 1, commit 0123abcd4567 replaced the step that failed.", "root_cause": "The click never reached the callback.",
           "unsure": "It is inferred, not seen. A few green nightlies would settle it."}
FAILED_ONCE = dict(spec=spec(["passed"] * 10 + ["failed", "passed"], last_failed=NIGHT, labels=["feature: alpha"]))


def nights(count=12):
    """The window, newest first: the nightlies of 2026-11-19 back to 2026-11-08. FAILED_ONCE failed on 2026-11-09."""
    return [{"run_id": 300 - i, "created_at": f"2026-11-{19 - i:02d}T00:00:00Z", "report_found": True} for i in range(count)]


def api_pr(number=9160, merged_at=MERGED_AT, sha=SHA, base="main"):
    return {"number": number, "html_url": f"https://github.com/o/r/pull/{number}", "title": "test: drive the flow over http", "merged_at": merged_at,
            "merge_commit_sha": sha, "base": {"ref": base, "repo": {"default_branch": "main"}}}


def found(v, answers, window, gh):
    with mock.patch.object(linear_ticket, "gh_api", side_effect=lambda p: gh[p]), redirect_stderr(io.StringIO()) as err:
        return found_fix(v, answers, "o/r", window), err.getvalue()


class FoundFixTest(unittest.TestCase):
    BY_COMMIT = {f"repos/o/r/commits/{SHA[:12]}/pulls": [api_pr()]}

    def test_a_merged_commit_the_fixer_names_closes_the_ticket_when_the_nightlies_since_are_green(self):
        v, _ = found(verdict("active", **FAILED_ONCE), fixer(COVERED), nights(), self.BY_COMMIT)
        self.assertEqual((v["verdict"], v["reason"]), ("fixed", "merged PR #9160 was found by the fixer and it passed 10 nightlies since"))
        self.assertEqual(v["pr"], {"number": 9160, "url": "https://github.com/o/r/pull/9160", "title": "test: drive the flow over http", "merged_at": MERGED_AT, "passed_since": 10})
        self.assertEqual(v["fixer"], COVERED)
        lines = ("**This is already fixed.**\n\n" + TEST + "- **Nightlies:** failed 1 of the last 12, last on [2026-11-19](https://x/runs/100)\n"
                 "- **Fix:** [PR #9160](https://github.com/o/r/pull/9160), merged 2026-11-09{out}\n- **Since the fix:** passed 10 nightlies, no failure\n"
                 "- **Ticket:** moved to {state}\n\n**What I found**\nThe click never reached the callback.\n\n**Not sure**\nIt is inferred, not seen. A few green nightlies would settle it." + NEXT)
        for out, state, tag, closing in (((False, ""), "Ready for Release", "", f"If it comes back, reopen this ticket and {BY_HAND}."),
                                         ((True, "v5.0.0"), "Released", ", released in `v5.0.0`", f"If it comes back, reopen this ticket and {BY_HAND}."),
                                         ((None, ""), "Ready for Release", "", f"I could not check whether the fix is in a release yet. Later, {BY_HAND} and I check once more.")):
            with mock.patch.object(linear_ticket, "released", return_value=out):
                body, moved = answer(v, WHO, RUN, "o/r", fixer(COVERED), in_progress=True)
            self.assertEqual(moved, state, out)
            self.assertIn(TITLE + lines.format(out=tag, state=state) + closing + FOOT, body, out)
            for gone in ("No fix from me", "moved back", "No action needed.", "**Result:**"):
                self.assertNotIn(gone, body, f"{out}: the ticket closes, so nothing says it stays open or needs nobody")
        with mock.patch.object(linear_ticket, "released", return_value=(False, "")):
            quiet = answer(dict(v, fixer=dict(COVERED, root_cause="", unsure="", confidence="verified")), WHO, RUN, "o/r")[0]
        self.assertIn("- **Since the fix:** passed 10 nightlies, no failure\n- **Ticket:** moved to Ready for Release" + NEXT + "If it comes back, reopen this ticket and", quiet,
                      "without a cause or a doubt the fix and the nightlies stand alone, and the way back is still named")

    def test_the_fixer_may_link_the_ticket_that_asked_and_the_ticket_still_closes(self):
        v, _ = found(verdict("active", **FAILED_ONCE), fixer(dict(COVERED, ticket_url=THIS_TICKET)), nights(), self.BY_COMMIT)
        self.assertEqual((v["verdict"], v["pr"]["number"]), ("fixed", 9160), "the ticket that asked is no other issue, here as in the comment")
        other = verdict("active", **FAILED_ONCE)
        self.assertIs(found(other, fixer(dict(COVERED, ticket_url="https://linear.app/loft/issue/ENGQA-12/x")), nights(), self.BY_COMMIT)[0], other, "ENGQA-12 is not ENGQA-1")

    def test_a_fix_for_another_failure_than_the_tickets_closes_nothing(self):
        asked = verdict("active", **FAILED_ONCE)
        res = dict(COVERED, differs_from_ticket="This run failed in setup, the ticket is about the restore.")
        v, _ = found(asked, fixer(res), nights(), self.BY_COMMIT)
        self.assertIs(v, asked, "the merged change fixes the failure the fixer looked at, not the one the ticket describes")
        body, state = answer(v, WHO, RUN, "o/r", fixer(res), in_progress=True)
        self.assertEqual(state, "Backlog")
        self.assertIn(NO_FIX_HEAD + TEST, body)
        self.assertIn("- **Result:** already fixed by [commit 0123abcd45](https://github.com/o/r/commit/0123abcd4567)\n- **Ticket:** moved back to Backlog\n\n"
                      "**Not this ticket's failure**\nThis run failed in setup, the ticket is about the restore.\n\n**What I found**", body, "the person who asked reads why the ticket stays open")

    def test_a_guess_or_a_doubt_needs_ten_green_nightlies_before_it_closes_a_ticket(self):
        asked = verdict("active", **FAILED_ONCE)
        nine = {f"repos/o/r/commits/{SHA[:12]}/pulls": [api_pr(merged_at="2026-11-10T12:00:00Z")]}
        three = {f"repos/o/r/commits/{SHA[:12]}/pulls": [api_pr(merged_at="2026-11-16T12:00:00Z")]}
        sure = dict(COVERED, confidence="verified", unsure="")
        for why, res in (("the fixer marked its answer a guess", COVERED), ("a guess without words", dict(COVERED, unsure="")), ("the answer carries no confidence", dict(sure, confidence=None)),
                         ("an unknown confidence", dict(sure, confidence="sure")),
                         ("a verified answer that still names a doubt", dict(sure, unsure="It is inferred, not seen. A few green nightlies would settle it."))):
            self.assertIs(found(asked, fixer(res), nights(), nine)[0], asked, f"{why}: 9 green nightlies since the merge are too few")
            self.assertIs(found(asked, fixer(res), nights(), three)[0], asked, f"{why}: 3 are too few")
            v, _ = found(asked, fixer(res), nights(), self.BY_COMMIT)
            self.assertEqual((v["verdict"], v["pr"]["passed_since"]), ("fixed", 10), f"{why}: 10 are enough")
        v, _ = found(asked, fixer(sure), nights(), three)
        self.assertEqual((v["verdict"], v["pr"]["passed_since"]), ("fixed", 3), "an answer the fixer verified, with nothing left in `unsure`, closes after 3, like a merged fix that names the ticket")

    def test_a_merged_pull_request_the_fixer_names_counts_the_same(self):
        for ref in ("https://github.com/o/r/pull/9160", "PR #9160"):
            v, _ = found(verdict("active", **FAILED_ONCE), fixer(dict(COVERED, fixed_by=ref)), nights(), {"repos/o/r/pulls/9160": api_pr()})
            self.assertEqual((v["verdict"], v["pr"]["number"], v["pr"]["passed_since"]), ("fixed", 9160, 10), ref)

    def test_the_ticket_stays_open_when_the_change_is_not_merged_to_the_default_branch(self):
        asked = verdict("active", **FAILED_ONCE)
        by_pr = fixer(dict(COVERED, fixed_by="https://github.com/o/r/pull/9160"))
        for why, answers, gh in (("the PR is still open", by_pr, {"repos/o/r/pulls/9160": api_pr(merged_at=None)}),
                                 ("the PR went into a release branch, which no nightly runs", by_pr, {"repos/o/r/pulls/9160": api_pr(base="release-4.9")}),
                                 ("the commit sits in a PR whose merge commit is another one", fixer(COVERED), {f"repos/o/r/commits/{SHA[:12]}/pulls": [api_pr(sha="f" * 40)]}),
                                 ("no PR brought the commit in", fixer(COVERED), {f"repos/o/r/commits/{SHA[:12]}/pulls": []})):
            v, _ = found(asked, answers, nights(), gh)
            self.assertIs(v, asked, why)

    def test_the_ticket_stays_open_when_the_nightlies_since_do_not_agree(self):
        late = {f"repos/o/r/commits/{SHA[:12]}/pulls": [api_pr(merged_at="2026-11-17T12:00:00Z")]}
        for why, history, gh in (("it failed again after the merge", ["passed", "passed", "failed"] + ["passed"] * 9, self.BY_COMMIT),
                                 ("only 2 nightlies ran since the merge", ["passed"] * 10 + ["failed", "passed"], late),
                                 ("the nightlies since had no report for it", ["passed", "passed"] + ["no-report"] * 7 + ["passed", "failed", "passed"], self.BY_COMMIT),
                                 ("three passes, then the nightly skipped it six times", ["skipped"] * 6 + ["passed"] * 4 + ["failed", "passed"], self.BY_COMMIT),
                                 ("three passes, then six nightlies without a report", ["no-report"] * 6 + ["passed"] * 4 + ["failed", "passed"], self.BY_COMMIT),
                                 ("one nightly since the merge has it pending", ["passed"] * 4 + ["pending"] + ["passed"] * 5 + ["failed", "passed"], self.BY_COMMIT),
                                 ("one report since the merge lacks it", ["passed"] * 4 + ["absent"] + ["passed"] * 5 + ["failed", "passed"], self.BY_COMMIT)):
            asked = verdict("active", spec=spec(history, last_failed=NIGHT, labels=["feature: alpha"]))
            v, _ = found(asked, fixer(COVERED), nights(), gh)
            self.assertIs(v, asked, why)
        body, state = answer(asked, WHO, RUN, "o/r", fixer(COVERED), in_progress=True)
        self.assertEqual(state, "Backlog", "as before: no fix PR, the ticket goes back where it was")
        self.assertIn(NO_FIX_HEAD + TEST, body)
        self.assertIn("- **Result:** already fixed by [commit 0123abcd45](https://github.com/o/r/commit/0123abcd4567)\n- **Ticket:** moved back to Backlog\n\n"
                      "**What I found**\nThe click never reached the callback.\n\n**Not sure**", body)
        self.assertTrue(body.endswith(FOOT))

    def test_only_a_plain_already_fixed_answer_closes_the_ticket(self):
        asked = verdict("active", **FAILED_ONCE)
        for why, res in (("the fixer asks for a person", dict(COVERED, escalated=True)),
                         ("an issue tracks it", dict(COVERED, ticket_url="https://linear.app/loft/issue/ENGPLAT-5/x")),
                         ("the fixer opened a PR", dict(COVERED, action_taken="pr", pr_url=FIX_PR)),
                         ("the council rejected a fix", dict(COVERED, reason="fix rejected: the council objected.")),
                         ("the commit is named in the prose only", dict(COVERED, fixed_by="", reason="Rule 1: commit 0123abcd4567 on main already fixes the wait.")),
                         ("the reference is another repository's", dict(COVERED, fixed_by="https://github.com/o/other/pull/9160"))):
            v, _ = found(asked, fixer(res), nights(), self.BY_COMMIT)
            self.assertIs(v, asked, why)
        for why, v, answers, window in (("two groups answered", asked, fixer(COVERED) + fixer(COVERED, "feature: beta"), nights()),
                                        ("the fixer did not run", asked, None, nights()),
                                        ("the fixer step failed", asked, fixer(None), nights()),
                                        ("the nightlies are not at hand", asked, fixer(COVERED), None),
                                        ("the verdict was not active", verdict("quiet", **FAILED_ONCE), fixer(COVERED), nights())):
            self.assertIs(found(v, answers, window, self.BY_COMMIT)[0], v, why)

    def test_a_change_that_cannot_be_read_leaves_the_ticket_as_it_is(self):
        asked = verdict("active", **FAILED_ONCE)
        with mock.patch.object(linear_ticket, "gh_api", side_effect=subprocess.CalledProcessError(1, "gh")), redirect_stderr(io.StringIO()) as err:
            v = found_fix(asked, fixer(COVERED), "o/r", nights())
        self.assertIs(v, asked)
        self.assertIn("::warning::the fix the fixer named, 0123abcd4567, could not be read, the ticket stays as it is", err.getvalue())


class FollowUpTest(unittest.TestCase):
    TEXT = "✅ *alpha* · <https://github.com/o/r/pull/9|PR #9> is ready for review\n\n• 3 feature runs green\n\n@qa-team"

    def test_dry_run_renders_and_reads_nothing(self):
        with mock.patch.object(linear_ticket, "linear_query") as q:
            out = follow_up("handover", "ENGQA-1", self.TEXT, 9, "tok", True)
        q.assert_not_called()
        self.assertEqual((out["posted"], out["body"]), (False, "✅ **alpha** · [PR #9](https://github.com/o/r/pull/9) is ready for review\n\n• 3 feature runs green\n"))

    def test_posts_once_per_pr_and_kind(self):
        calls = []

        def query(token, q, variables):
            calls.append(q.split("(")[0].strip())
            if q.startswith("query"):
                return {"issue": {"id": "issue-uuid", "comments": {"nodes": comments}}}
            return {"commentCreate": {"success": True, "comment": {"url": "https://linear.app/c/2"}}}
        comments = [{"body": "[PR #9](https://github.com/o/r/pull/9) needs a person"}]
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
            out = follow_up("handover", "ENGQA-1", self.TEXT, 9, "tok", False)
        self.assertEqual((out["posted"], out["comment_url"], calls), (True, "https://linear.app/c/2", ["query", "mutation"]), "a needs-person reply does not stop the hand-over")
        comments.append({"body": "✅ **alpha** · [PR #9](https://github.com/o/r/pull/9) is ready for review"})
        calls.clear()
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
            out = follow_up("handover", "ENGQA-1", self.TEXT, 9, "tok", False)
        self.assertEqual((out["posted"], calls), (False, ["query"]))
        self.assertIn("already carries this reply", out["reason"])

    def test_a_reply_mentions_the_person_the_bots_report_on_that_pr_mentioned(self):
        report = ("🤖 **Flake fixer report** · `Alpha does the thing`\n\n• **alpha** → fix written, [PR #9](https://github.com/o/r/pull/9) is being verified\n\n"
                  "I reply here when the PR is ready for review or needs a person. Moved the ticket to In Review.\n"
                  f"[Autopilot run]({RUN}) · cc {WHO}")
        other = report.replace("PR #9]", "PR #8]").replace("/pull/9", "/pull/8").replace(WHO, "https://linear.app/loft/profiles/someone.else")
        posted = []

        def query_with(comments):
            def query(token, q, variables):
                if q.startswith("query"):
                    return {"issue": {"id": "issue-uuid", "comments": {"nodes": [{"body": c} for c in comments]}}}
                posted.append(variables["input"]["body"])
                return {"commentCreate": {"success": True, "comment": {"url": "u"}}}
            return query
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query_with([other, report])):
            out = follow_up("handover", "ENGQA-1", self.TEXT, 9, "tok", False)
        want = f"✅ **alpha** · [PR #9](https://github.com/o/r/pull/9) is ready for review\n\n• 3 feature runs green\n\ncc {WHO}\n"
        self.assertEqual((out["body"], posted[-1]), (want, want), "ENGQA-2111: every answer on the ticket mentions the person who asked, the later replies too")
        for comments, why in (([other], "a report on another PR names another run's requester"),
                              ([report.replace("🤖 ", "")], "only the bot's report counts, not a comment that quotes it"),
                              ([report.rsplit(" · cc ", 1)[0]], "a run started by hand without a requester has nobody to mention"), ([], "no report at all")):
            with mock.patch.object(linear_ticket, "linear_query", side_effect=query_with(comments)):
                out = follow_up("handover", "ENGQA-1", self.TEXT, 9, "tok", False)
            self.assertEqual(out["body"], "✅ **alpha** · [PR #9](https://github.com/o/r/pull/9) is ready for review\n\n• 3 feature runs green\n", why)

    def test_a_reply_mentions_the_person_the_pr_is_stamped_with_before_any_report_exists(self):
        stamped = "Opened by the flake fixer bot for [ENGQA-1](https://linear.app/loft/issue/ENGQA-1) after nightly run [1](u).\n\n<!-- flake-autopilot-requester user-1 -->\n"
        report = f"🤖 **Flake fixer report**\n\n• **alpha** → fix written, [PR #9](https://github.com/o/r/pull/9) is being verified\n\n[Autopilot run]({RUN}) · cc https://linear.app/loft/profiles/someone.else"
        asked, posted = [], []

        def query_with(comments, name="anvesh.puli"):
            def query(token, q, variables):
                if "user(" in q:
                    asked.append(variables["id"])
                    if name is None:
                        raise RuntimeError("Linear is down")
                    return {"user": {"displayName": name}}
                if q.startswith("query"):
                    return {"issue": {"id": "issue-uuid", "comments": {"nodes": [{"body": c} for c in comments]}}}
                posted.append(variables["input"]["body"])
                return {"commentCreate": {"success": True, "comment": {"url": "u"}}}
            return query
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query_with([])):
            out = follow_up("handover", "ENGQA-1", self.TEXT, 9, "tok", False, stamped)
        want = f"✅ **alpha** · [PR #9](https://github.com/o/r/pull/9) is ready for review\n\n• 3 feature runs green\n\ncc {WHO}\n"
        self.assertEqual((out["body"], posted[-1], asked), (want, want, ["user-1"]),
                         "a fast verification replies before the run's first report is on the ticket; who asked is on the PR from the start")
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query_with([report])):
            self.assertEqual(follow_up("handover", "ENGQA-1", self.TEXT, 9, "tok", False, stamped)["body"], want, "the PR's stamp comes before what a report says")
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query_with([report], name=None)), redirect_stderr(io.StringIO()):
            out = follow_up("handover", "ENGQA-1", self.TEXT, 9, "tok", False, stamped)
        self.assertTrue(out["body"].endswith("\n\ncc https://linear.app/loft/profiles/someone.else\n"), "a lookup that fails falls back to the report")

    def test_only_a_reply_s_first_line_says_what_became_of_the_pr(self):
        quoted = [{"body": "🤖 **Flake fixer report**\n\n• **alpha** → fix written. Not sure: [PR #9](https://github.com/o/r/pull/9) is ready for review once the logs are read."}]

        def query(token, q, variables):
            return {"issue": {"id": "issue-uuid", "comments": {"nodes": quoted}}} if q.startswith("query") else {"commentCreate": {"success": True, "comment": {"url": "u"}}}
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
            out = follow_up("handover", "ENGQA-1", self.TEXT, 9, "tok", False)
        self.assertTrue(out["posted"], "the fixer's words further down in an earlier comment are not a hand-over")


def fix_pr(number=9, merged_=True, branch="flake-fixer/44700000000-sso", ticket="ENGQA-1"):
    first = (f"Opened by the flake fixer bot for [{ticket}](https://linear.app/loft/issue/{ticket}) after nightly run " if ticket else "Opened by the flake fixer bot after nightly run ")
    return {"number": number, "html_url": f"https://github.com/o/r/pull/{number}", "merged": merged_, "head": {"ref": branch},
            "body": first + "[44700000000](https://github.com/o/r/actions/runs/44700000000). Draft until a person reviews it.\n\n## Spec\n"}


def merged_linear(state=("In Review", "started"), comments=()):
    calls = []
    issue = {"id": "issue-uuid", "state": {"name": state[0], "type": state[1]}, "comments": {"nodes": [{"body": c} for c in comments]},
             "team": {"states": {"nodes": [{"id": "s-rfr", "name": "Ready for Release", "type": "started"}]}}}

    def query(token, q, variables):
        calls.append((q.split("(")[0].strip(), variables))
        if q.startswith("query"):
            return {"issue": issue}
        if "issueUpdate" in q:
            return {"issueUpdate": {"success": True}}
        return {"commentCreate": {"success": True, "comment": {"url": "https://linear.app/c/3"}}}
    return calls, query


class MergedTest(unittest.TestCase):
    def test_a_merged_ticket_pr_moves_the_ticket_and_says_so(self):
        calls, query = merged_linear()
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
            out = merged(fix_pr(), "tok", False)
        self.assertEqual((out["ticket"], out["state"], out["moved_to"], out["comment_url"]), ("ENGQA-1", "Ready for Release", "Ready for Release", "https://linear.app/c/3"))
        self.assertEqual(out["body"], "✅ [PR #9](https://github.com/o/r/pull/9) is merged. Moved the ticket to Ready for Release.\n")
        self.assertEqual(calls[0][1], {"id": "ENGQA-1"}, "the ticket is read by the id the PR names")
        self.assertIn({"id": "issue-uuid", "input": {"stateId": "s-rfr"}}, [c[1] for c in calls])
        self.assertEqual(calls[-1][1], {"input": {"issueId": "issue-uuid", "body": out["body"]}})

    def test_the_merged_note_mentions_the_person_the_bots_report_on_that_pr_mentioned(self):
        report = f"🤖 **Flake fixer report**\n\n• **alpha** → fix written, [PR #9](https://github.com/o/r/pull/9) is being verified\n\n[Autopilot run]({RUN}) · cc {WHO}\n"
        calls, query = merged_linear(comments=(report,))
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
            out = merged(fix_pr(), "tok", False)
        self.assertEqual(out["body"], f"✅ [PR #9](https://github.com/o/r/pull/9) is merged. Moved the ticket to Ready for Release. cc {WHO}\n")
        self.assertEqual(calls[-1][1], {"input": {"issueId": "issue-uuid", "body": out["body"]}})

    def test_the_merged_note_mentions_the_person_the_pr_is_stamped_with(self):
        pr = fix_pr()
        pr["body"] += "\n\n<!-- flake-autopilot-requester user-1 -->\n"
        calls, query = merged_linear()
        with mock.patch.object(linear_ticket, "linear_query", side_effect=lambda token, q, v: {"user": {"displayName": "anvesh.puli"}} if "user(" in q else query(token, q, v)):
            out = merged(pr, "tok", False)
        self.assertEqual(out["body"], f"✅ [PR #9](https://github.com/o/r/pull/9) is merged. Moved the ticket to Ready for Release. cc {WHO}\n")

    def test_a_merged_ticket_pr_with_the_status_block_on_top_still_moves_its_ticket(self):
        import verify_fix
        pr = fix_pr()
        pr["body"] = verify_fix.with_status(pr["body"], "✅ **Status:** verified in round 1, ready for review.")
        calls, query = merged_linear()
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
            out = merged(pr, "tok", False)
        self.assertEqual((out["ticket"], out["moved_to"]), ("ENGQA-1", "Ready for Release"),
                         "every verified PR carries the status block on top; the ticket line is the first line below it")

    def test_a_closed_or_already_moved_ticket_keeps_its_state_and_the_note_claims_no_move(self):
        for state in (("Released", "completed"), ("Canceled", "canceled"), ("Ready for Release", "started")):
            calls, query = merged_linear(state=state)
            with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
                out = merged(fix_pr(), "tok", False)
            self.assertEqual((out["state"], out["moved_to"], out["body"]), (None, None, "✅ [PR #9](https://github.com/o/r/pull/9) is merged.\n"), state)
            self.assertFalse(any("stateId" in str(c[1]) for c in calls), state)

    def test_a_second_run_for_the_same_pr_posts_nothing(self):
        calls, query = merged_linear(comments=["✅ [PR #9](https://github.com/o/r/pull/9) is merged. Moved the ticket to Ready for Release."])
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
            out = merged(fix_pr(), "tok", False)
        self.assertEqual([c[0] for c in calls], ["query"])
        self.assertIn("already says PR #9 is merged", out["reason"])
        calls, query = merged_linear(comments=["✅ [PR #19](https://github.com/o/r/pull/19) is merged."])
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
            self.assertEqual(merged(fix_pr(), "tok", False)["moved_to"], "Ready for Release", "another PR's note does not count")

    def test_prs_that_are_not_a_merged_ticket_fix_touch_nothing(self):
        cases = ((fix_pr(merged_=False), "closed without a merge, ENGQA-1 stays as it is"), (fix_pr(ticket=None), "names no ticket"),
                 (fix_pr(branch="engqa-1/by-hand"), "is not on a `flake-fixer/` branch"))
        for pr, want in cases:
            with mock.patch.object(linear_ticket, "linear_query") as q:
                out = merged(pr, "tok", False)
            q.assert_not_called()
            self.assertIn(want, out["reason"])
            self.assertEqual((out["body"], out["moved_to"]), ("", None))

    def test_dry_run_renders_the_note_and_reads_nothing(self):
        with mock.patch.object(linear_ticket, "linear_query") as q:
            out = merged(fix_pr(), "", True)
        q.assert_not_called()
        self.assertEqual((out["state"], out["moved_to"], out["body"]), ("Ready for Release", None, "✅ [PR #9](https://github.com/o/r/pull/9) is merged. Moved the ticket to Ready for Release.\n"))

    def test_a_pr_the_label_step_refused_keeps_the_ticket_out_of_in_review(self):
        res = {"classification": "flaky", "action_taken": "pr", "pr_url": "https://github.com/o/r/pull/9", "pr_accepted": False, "pr_rejected": "not the bot's open draft on its branch",
               "reason": "x", "escalated": False}
        body, state = answer(verdict("active"), WHO, RUN, "o/r", [{"label": "a", "result": res}], in_progress=True)
        self.assertEqual(state, "Backlog", "no fix under way, so the ticket goes back where it was, not to In Review")
        self.assertIn("**No fix from me.", body)
        self.assertIn("- **Result:** the fixer named [PR #9](https://github.com/o/r/pull/9), not the bot's open draft on its branch, so it was not verified", body)
        res["pr_accepted"] = True
        self.assertEqual(answer(verdict("active"), WHO, RUN, "o/r", [{"label": "a", "result": res}], in_progress=True)[1], "In Review")

    def test_a_failed_run_tells_the_ticket_and_moves_it_back(self):
        """Item 11 of ENGQA-2190: a run that died before a verdict used to leave the ticket In Progress with no word."""
        body, state = answer(verdict("failed-run", reason="the run failed before a verdict"), WHO, RUN, "o/r", in_progress=True)
        self.assertIn("**The run failed before I could decide. Needs a person, see the run.**", body)
        self.assertIn("- **Ticket:** moved back to Backlog", body)
        self.assertEqual(state, "Backlog")
        body, state = answer(verdict("failed-run"), WHO, RUN, "o/r")
        self.assertIsNone(state, "a ticket this run never moved stays where it is")
        self.assertNotIn("moved", body)

    def test_main_without_a_verdict_file_answers_a_failed_run(self):
        with tempfile.TemporaryDirectory() as d:
            ticket_path, out = os.path.join(d, "ticket.json"), os.path.join(d, "answer.json")
            with open(ticket_path, "w") as f:
                json.dump({"ticket": verdict("quiet")["ticket"], "spec": spec()}, f)
            argv = ["linear_ticket.py", "--repo", "o/r", "--verdict", os.path.join(d, "missing", "verdict.json"), "--ticket", ticket_path, "--in-progress", "true",
                    "--run-url", RUN, "--out", out, "--dry-run"]
            with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, {"LINEAR_TOKEN": "", "QA_BOT_CLIENT_SECRET": ""}), \
                    mock.patch.object(linear_ticket, "mention", return_value=WHO), mock.patch.object(linear_ticket, "last_asked", return_value=""), \
                    redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                main()
            with open(out) as f:
                result = json.load(f)
        self.assertEqual((result["ticket"], result["verdict"], result["state"], result["dry_run"]), ("ENGQA-1", "failed-run", "Backlog", True))
        self.assertIn("The run failed before I could decide", result["body"])

    def test_main_reads_the_pr_and_needs_no_verdict(self):
        with tempfile.TemporaryDirectory() as d:
            out, summary = os.path.join(d, "merged.json"), os.path.join(d, "summary")
            argv = ["linear_ticket.py", "--repo", "o/r", "--merged-pr", "9", "--out", out, "--summary", summary]
            with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, {"LINEAR_TOKEN": "", "QA_BOT_CLIENT_SECRET": ""}), mock.patch.object(linear_ticket, "gh_api", return_value=fix_pr()) as api, \
                    redirect_stdout(io.StringIO()) as printed, redirect_stderr(io.StringIO()):
                main()
            api.assert_called_once_with("repos/o/r/pulls/9")
            with open(out) as f:
                result = json.load(f)
            with open(summary) as f:
                text = f.read()
        self.assertEqual((result["ticket"], result["dry_run"], result["state"]), ("ENGQA-1", True, "Ready for Release"))
        self.assertIn("### Answer on ENGQA-1 (dry run, nothing written)", text)
        self.assertIn("> ✅ [PR #9](https://github.com/o/r/pull/9) is merged. Moved the ticket to Ready for Release.", text)
        self.assertEqual(printed.getvalue(), result["body"] + "\n")

    def run_merged(self, pr, *extra):
        with tempfile.TemporaryDirectory() as d:
            argv = ["linear_ticket.py", "--repo", "o/r", "--merged-pr", "9", "--out", os.path.join(d, "merged.json")] + list(extra)
            env = {"QA_BOT_CLIENT_ID": "client", "QA_BOT_CLIENT_SECRET": "s3cret", "LINEAR_TOKEN": "stored"}
            with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, env), mock.patch.object(linear_ticket, "gh_api", return_value=pr), \
                    mock.patch.object(linear_ticket, "linear_token", return_value="minted") as mint, mock.patch.object(linear_ticket, "merged", wraps=merged) as seen, \
                    mock.patch.object(linear_ticket, "linear_query", side_effect=merged_linear()[1]), redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                main()
            return mint, seen.call_args[0][1:]

    def test_main_mints_a_token_only_for_a_merged_pr_that_names_a_ticket(self):
        mint, args = self.run_merged(fix_pr())
        mint.assert_called_once()
        self.assertEqual(args, ("minted", False))
        for pr, extra in ((fix_pr(ticket=None), ()), (fix_pr(merged_=False), ()), (fix_pr(), ("--dry-run",))):
            mint, args = self.run_merged(pr, *extra)
            mint.assert_not_called()
            self.assertEqual(args, ("", True))

    def test_main_without_a_verdict_or_a_pr_is_an_error(self):
        with mock.patch.object(sys, "argv", ["linear_ticket.py", "--out", "x"]), redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                main()
        self.assertIn("one of --verdict, --merged-pr and --start is required", err.getvalue())


def live(name, kind):
    return {"issue": {"id": "issue-uuid", "state": {"name": name, "type": kind}, "team": {"states": {"nodes": [
        {"id": "s-backlog", "name": "Backlog", "type": "backlog"}, {"id": "s-progress", "name": "In Progress", "type": "started"},
        {"id": "s-review", "name": "In Review", "type": "started"}]}}}}


TICKET_AT_START = {"id": "ENGQA-1", "uuid": "issue-uuid", "state": {"name": "Backlog", "type": "backlog"}}
NO_FIX = {"action_taken": "none", "classification": "bug", "escalated": True, "ticket_url": "https://linear.app/loft/issue/ENGQA-1/x", "root_cause": "The platform returns 409."}


class InProgressTest(unittest.TestCase):
    def test_a_ticket_nobody_started_moves_to_in_progress_without_a_comment(self):
        for name, kind in (("Backlog", "backlog"), ("Todo", "unstarted"), ("Triage", "triage")):
            calls, query = fake_linear(states=live(name, kind))
            with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
                out = started(dict(TICKET_AT_START, state={"name": name, "type": kind}), "tok", False)
            self.assertEqual((out["state"], out["moved_to"]), ("In Progress", "In Progress"), name)
            self.assertEqual([c[1] for c in calls][1:], [{"id": "issue-uuid", "input": {"stateId": "s-progress"}}], "one move, no comment")

    def test_a_ticket_someone_works_on_or_closed_keeps_its_state(self):
        for name, kind in (("In Progress", "started"), ("In Review", "started"), ("Investigating", "started"), ("Released", "completed"), ("Canceled", "canceled")):
            with mock.patch.object(linear_ticket, "linear_query") as q:
                out = started(dict(TICKET_AT_START, state={"name": name, "type": kind}), "tok", False)
            q.assert_not_called()
            self.assertEqual((out["state"], out["moved_to"], out["reason"]), (None, None, f"ENGQA-1 is {name}, its state stays"))

    def test_a_person_who_picked_it_up_since_the_ticket_was_read_wins(self):
        calls, query = fake_linear(states=live("In Review", "started"))
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query), redirect_stderr(io.StringIO()):
            out = started(TICKET_AT_START, "tok", False)
        self.assertEqual((out["state"], out["moved_to"], len(calls)), ("In Progress", None, 1))

    def test_dry_run_reads_and_writes_nothing(self):
        with mock.patch.object(linear_ticket, "linear_query") as q:
            out = started(TICKET_AT_START, "", True)
        q.assert_not_called()
        self.assertEqual((out["state"], out["moved_to"]), ("In Progress", None))

    def test_without_a_fix_pr_the_ticket_goes_back_and_the_report_says_so(self):
        body, state = answer(verdict("active", **ACTIVE), WHO, RUN, "o/r", fixer(NO_FIX), in_progress=True)
        self.assertEqual(state, "Backlog")
        self.assertIn("- **Ticket:** moved back to Backlog\n\n**What I found**\nThe platform returns 409." + FOOT, body)
        body, state = answer(verdict("active", **ACTIVE), WHO, RUN, "o/r", fixer(None), in_progress=True)
        self.assertEqual((state, "- **Ticket:** moved back to Backlog\n" in body), ("Backlog", True), "a failed fixer step does not leave it In Progress either")

    def test_a_fix_pr_goes_on_to_in_review_and_nothing_goes_back(self):
        body, state = answer(verdict("active", **ACTIVE), WHO, RUN, "o/r", fixer({"action_taken": "pr", "pr_url": FIX_PR, "classification": "flaky"}), in_progress=True)
        self.assertEqual(state, "In Review")
        self.assertNotIn("back to", body)

    def test_nothing_goes_back_when_the_run_never_moved_the_ticket(self):
        body, state = answer(verdict("active", **ACTIVE), WHO, RUN, "o/r", fixer(NO_FIX))
        self.assertEqual((state, "back to" in body), (None, False))
        working = {"name": "In Progress", "type": "started"}
        body, state = answer(verdict("active", state=working, **ACTIVE), WHO, RUN, "o/r", fixer(NO_FIX), in_progress=True)
        self.assertEqual((state, "back to" in body), (None, False), "a person's In Progress is not the bot's to undo")
        body, state = answer(verdict("outdated", evidence=GREEN), WHO, RUN, "o/r", None, in_progress=True)
        self.assertEqual(state, "Canceled")

    def test_the_move_back_happens_only_while_the_ticket_is_still_in_progress(self):
        calls, query = fake_linear(states=live("In Progress", "started"))
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
            out = apply("tok", TICKET_AT_START, "body", "Backlog", only_from="In Progress")
        self.assertEqual(out["moved_to"], "Backlog")
        self.assertIn({"id": "issue-uuid", "input": {"stateId": "s-backlog"}}, [c[1] for c in calls])
        calls, query = fake_linear(states=live("In Review", "started"))
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query), redirect_stderr(io.StringIO()):
            out = apply("tok", TICKET_AT_START, "body", "Backlog", only_from="In Progress")
        self.assertEqual((out["moved_to"], [c[0] for c in calls]), (None, ["query", "mutation"]), "it stays where a person put it, the report is still posted")

    def run_start(self, ticket, env, *extra):
        with tempfile.TemporaryDirectory() as d:
            paths = {k: os.path.join(d, k) for k in ("ticket.json", "started.json", "summary", "out")}
            with open(paths["ticket.json"], "w") as f:
                json.dump({"ticket": ticket, "status": "one"}, f)
            argv = ["linear_ticket.py", "--start", paths["ticket.json"], "--out", paths["started.json"], "--summary", paths["summary"], "--github-output", paths["out"]] + list(extra)
            with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, dict({"QA_BOT_CLIENT_SECRET": ""}, **env), clear=False), redirect_stderr(io.StringIO()):
                main()
            with open(paths["summary"]) as f:
                return outputs_of(paths["out"]), f.read()

    def test_main_start_tells_the_run_whether_the_ticket_is_in_progress(self):
        with mock.patch.object(linear_ticket, "linear_query") as q:
            outputs, summary = self.run_start(TICKET_AT_START, {"LINEAR_TOKEN": ""})
            self.assertEqual((outputs["in-progress"], "ENGQA-1 would move to In Progress" in summary), ("true", True), "a dry run renders the whole path")
            outputs, summary = self.run_start(dict(TICKET_AT_START, state={"name": "In Review", "type": "started"}), {"LINEAR_TOKEN": "tok"})
            self.assertEqual((outputs["in-progress"], "ENGQA-1 is In Review, its state stays" in summary), ("false", True))
        q.assert_not_called()
        calls, query = fake_linear(states=live("Backlog", "backlog"))
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
            outputs, summary = self.run_start(TICKET_AT_START, {"LINEAR_TOKEN": "tok"})
        self.assertEqual((outputs["in-progress"], "ENGQA-1 moved to In Progress" in summary), ("true", True))
        calls, query = fake_linear(states=live("In Review", "started"))
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
            outputs, summary = self.run_start(TICKET_AT_START, {"LINEAR_TOKEN": "tok"})
        self.assertEqual((outputs["in-progress"], "ENGQA-1 did not move to In Progress" in summary), ("false", True))


def reports(*bodies):
    return {"issue": {"id": "issue-uuid", "state": {"name": "Backlog", "type": "backlog"}, "comments": {"nodes": [{"body": b} for b in bodies]}}}


class LastAskedTest(unittest.TestCase):
    OLD = "🤖 **Flake fixer report**\n\n**The test passes again.**\n\n---\n[Autopilot run](https://x/1) · cc https://linear.app/loft/profiles/first.asker"
    NEW = "🤖 **Flake fixer report**\n\n**A fix is already open for this test.**\n\n---\n[Autopilot run](https://x/2) · cc https://linear.app/loft/profiles/second.asker\n"

    def test_a_run_started_by_hand_tags_who_the_newest_report_was_for(self):
        with mock.patch.object(linear_ticket, "linear_query", return_value=reports(self.OLD, "Thanks!", self.NEW, "cc https://linear.app/loft/profiles/a.person")) as q:
            self.assertEqual(last_asked("tok", "ENGQA-1"), "https://linear.app/loft/profiles/second.asker", "the newest report of the bot, not a person's comment after it")
        self.assertEqual(q.call_args[0][2], {"id": "ENGQA-1"})
        old_shape = "🤖 **Flake fixer report** · `Alpha`\n\n• **alpha** → in progress\n[Autopilot run](https://x/3) · cc https://linear.app/loft/profiles/old.shape"
        with mock.patch.object(linear_ticket, "linear_query", return_value=reports(old_shape)):
            self.assertEqual(last_asked("tok", "ENGQA-1"), "https://linear.app/loft/profiles/old.shape", "a report written before this layout is read too")

    def test_no_report_no_token_or_no_answer_means_no_mention(self):
        for comments in ((), ("Thanks!",), ("🤖 **Flake fixer report**\n\n---\n[Autopilot run](https://x/1)",), ("🤖 x\ncc https://evil.example/profiles/x",)):
            with mock.patch.object(linear_ticket, "linear_query", return_value=reports(*comments)):
                self.assertEqual(last_asked("tok", "ENGQA-1"), "", comments)
        with mock.patch.object(linear_ticket, "linear_query") as q:
            self.assertEqual((last_asked("", "ENGQA-1"), last_asked("tok", "")), ("", ""))
        q.assert_not_called()
        for broken in (RuntimeError("boom"), OSError("down"), ValueError("bad")):
            with mock.patch.object(linear_ticket, "linear_query", side_effect=broken), redirect_stderr(io.StringIO()) as err:
                self.assertEqual(last_asked("tok", "ENGQA-1"), "")
            self.assertIn("::warning::the earlier reports on ENGQA-1 could not be read, the answer has no mention", err.getvalue())
        with mock.patch.object(linear_ticket, "linear_query", return_value={"issue": None}), redirect_stderr(io.StringIO()):
            self.assertEqual(last_asked("tok", "ENGQA-1"), "", "a ticket Linear does not return is no crash")


class MentionTest(unittest.TestCase):
    def test_profile_link_from_the_display_name(self):
        with mock.patch.object(linear_ticket, "linear_query", return_value={"user": {"displayName": "anvesh.puli"}}) as q:
            self.assertEqual(mention("tok", "user-1"), WHO)
        self.assertEqual(q.call_args[0][2], {"id": "user-1"})

    def test_no_requester_or_no_token_asks_nothing(self):
        with mock.patch.object(linear_ticket, "linear_query") as q:
            self.assertEqual((mention("tok", ""), mention("", "user-1")), ("", ""))
        q.assert_not_called()

    def test_a_failed_lookup_drops_the_mention(self):
        with mock.patch.object(linear_ticket, "linear_query", side_effect=RuntimeError("Linear: not found")), redirect_stderr(io.StringIO()) as err:
            self.assertEqual(mention("tok", "user-1"), "")
        self.assertIn("::warning::requester user-1", err.getvalue())


STATES = {"issue": {"state": {"name": "Backlog", "type": "backlog"}, "team": {"states": {"nodes": [
    {"id": "s-canceled", "name": "Canceled", "type": "canceled"}, {"id": "s-rfr", "name": "Ready for Release", "type": "started"}]}}}}
TICKET = {"id": "ENGQA-1", "uuid": "issue-uuid"}


def fake_linear(states=STATES, moved=True, commented=True):
    calls = []

    def query(token, q, variables):
        calls.append((q.split("(")[0].strip(), variables))
        if q.startswith("query"):
            return states
        if "issueUpdate" in q:
            return {"issueUpdate": {"success": moved}}
        return {"commentCreate": {"success": commented, "comment": {"url": "https://linear.app/c/1"}}}
    return calls, query


class ApplyTest(unittest.TestCase):
    def test_moves_first_then_comments(self):
        calls, query = fake_linear()
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
            out = apply("tok", TICKET, "body", "Canceled")
        self.assertEqual(out, {"moved_to": "Canceled", "comment_url": "https://linear.app/c/1"})
        self.assertEqual([c[0] for c in calls], ["query", "mutation", "mutation"])
        self.assertEqual(calls[1][1], {"id": "issue-uuid", "input": {"stateId": "s-canceled"}})
        self.assertEqual(calls[2][1], {"input": {"issueId": "issue-uuid", "body": "body"}})

    def test_no_state_only_comments(self):
        calls, query = fake_linear()
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
            self.assertEqual(apply("tok", TICKET, "body", None)["moved_to"], None)
        self.assertEqual(len(calls), 1)

    def test_a_ticket_closed_since_the_run_started_keeps_its_state(self):
        closed = json.loads(json.dumps(STATES))
        closed["issue"]["state"] = {"name": "Released", "type": "completed"}
        calls, query = fake_linear(states=closed)
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query), redirect_stderr(io.StringIO()):
            self.assertIsNone(apply("tok", TICKET, "body", "Canceled")["moved_to"])
        self.assertNotIn({"id": "issue-uuid", "input": {"stateId": "s-canceled"}}, [c[1] for c in calls])

    def test_ready_for_release_is_the_one_closed_state_that_moves_on(self):
        states = json.loads(json.dumps(STATES))
        states["issue"]["state"] = {"name": "Ready for Release", "type": "completed"}
        states["issue"]["team"]["states"]["nodes"].append({"id": "s-released", "name": "Released", "type": "completed"})
        calls, query = fake_linear(states=states)
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
            self.assertEqual(apply("tok", TICKET, "body", "Released")["moved_to"], "Released")
        self.assertIn({"id": "issue-uuid", "input": {"stateId": "s-released"}}, [c[1] for c in calls])
        calls, query = fake_linear(states=states)
        with mock.patch.object(linear_ticket, "linear_query", side_effect=query), redirect_stderr(io.StringIO()):
            self.assertIsNone(apply("tok", TICKET, "body", "Canceled")["moved_to"], "nothing else leaves it")

    def test_a_missing_state_or_a_refused_move_stops_before_the_comment(self):
        for states, moved, want in ((STATES, True, "has no state named Released"), (STATES, False, "refused to move")):
            calls, query = fake_linear(states=states, moved=moved)
            state = "Released" if "Released" in want else "Canceled"
            with mock.patch.object(linear_ticket, "linear_query", side_effect=query):
                with self.assertRaisesRegex(RuntimeError, want):
                    apply("tok", TICKET, "body", state)
            self.assertFalse(any("issueId" in c[1].get("input", {}) for c in calls), "no comment after a failed move")


class MainTest(unittest.TestCase):
    def run_main(self, v, env, *extra):
        with tempfile.TemporaryDirectory() as d:
            paths = {k: os.path.join(d, k) for k in ("verdict.json", "answer.json", "summary", "out")}
            with open(paths["verdict.json"], "w") as f:
                json.dump(v, f)
            argv = ["linear_ticket.py", "--repo", "o/r", "--verdict", paths["verdict.json"], "--run-url", RUN, "--out", paths["answer.json"],
                    "--summary", paths["summary"], "--github-output", paths["out"]] + list(extra)
            with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, dict({"QA_BOT_CLIENT_SECRET": ""}, **env), clear=False), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                main()
            with open(paths["answer.json"]) as f:
                result = json.load(f)
            with open(paths["summary"]) as f:
                summary = f.read()
            return result, summary, out.getvalue()

    def test_without_a_token_it_renders_and_writes_nothing(self):
        with mock.patch.object(linear_ticket, "linear_query") as q:
            result, summary, printed = self.run_main(verdict("outdated", evidence=GREEN), {"LINEAR_TOKEN": ""})
        q.assert_not_called()
        self.assertEqual((result["dry_run"], result["state"], result["moved_to"], result["comment_url"]), (True, "Canceled", None, None))
        self.assertTrue(result["body"].startswith("🤖 **Flake fixer report**"))
        self.assertIn("### Answer on ENGQA-1 (dry run, nothing written)", summary)
        self.assertIn("> 🤖 **Flake fixer report**\n>\n> **The test passes again.**\n>\n> - **Test:** `Alpha does the thing`\n> - **Nightlies:** no failure in the last 30\n", summary)
        self.assertEqual(printed, result["body"] + "\n")

    def test_dry_run_with_a_token_reads_the_mention_but_writes_nothing(self):
        calls, query = fake_linear()
        user = {"user": {"displayName": "anvesh.puli"}}
        with mock.patch.object(linear_ticket, "linear_query", side_effect=lambda t, q, v: user if "user(" in q else query(t, q, v)) as q:
            result, _, _ = self.run_main(verdict("outdated", evidence=GREEN), {"LINEAR_TOKEN": "tok"}, "--dry-run")
        self.assertEqual(q.call_count, 1)
        self.assertTrue(result["body"].endswith(f"cc {WHO}\n"))
        self.assertTrue(result["dry_run"])

    def test_a_run_that_moved_the_ticket_to_in_progress_puts_it_back_unless_a_person_moved_it(self):
        user = {"user": {"displayName": "anvesh.puli"}}
        for now, want in ((("In Progress", "started"), "Backlog"), (("In Review", "started"), None)):
            calls, query = fake_linear(states=live(*now))
            with mock.patch.object(linear_ticket, "linear_query", side_effect=lambda t, q, v: user if "user(" in q else query(t, q, v)):
                result, _, _ = self.run_main(verdict("active", **ACTIVE), {"LINEAR_TOKEN": "tok"}, "--in-progress", "true")
            self.assertEqual((result["state"], result["moved_to"]), ("Backlog", want), now)
            self.assertIn("- **Ticket:** moved back to Backlog\n", result["body"])
            self.assertTrue(result["comment_url"], "the report is posted either way")

    def test_a_fix_the_fixer_found_closes_the_ticket_only_with_the_nightlies_at_hand(self):
        user = {"user": {"displayName": "anvesh.puli"}}
        states = {"issue": {"id": "issue-uuid", "state": {"name": "In Progress", "type": "started"}, "team": {"states": {"nodes": [
            {"id": "s-backlog", "name": "Backlog", "type": "backlog"}, {"id": "s-rfr", "name": "Ready for Release", "type": "completed"}]}}}}
        gh = {f"repos/o/r/commits/{SHA[:12]}/pulls": [api_pr()], "repos/o/r/releases/latest": {"tag_name": "v5.0.0"}, "repos/o/r/pulls/9160": api_pr(),
              f"repos/o/r/compare/v5.0.0...{SHA}": {"status": "ahead"}}
        with tempfile.TemporaryDirectory() as d:
            os.mkdir(os.path.join(d, "flake-autopilot-agent-0"))
            for name, data in (("groups.json", {"selected": [{"label": "feature: alpha"}]}), ("ticket.json", {"window": nights()}),
                               ("flake-autopilot-agent-0/agent-input.json", {"group": {"label": "feature: alpha"}}), ("flake-autopilot-agent-0/agent-result.json", COVERED)):
                with open(os.path.join(d, name), "w") as f:
                    json.dump(data, f)
            read = ["--groups", os.path.join(d, "groups.json"), "--answers-dir", d, "--in-progress", "true"]
            for extra, want in ((["--ticket", os.path.join(d, "ticket.json")], ("fixed", "Ready for Release", "Ready for Release")),
                                (["--ticket", os.path.join(d, "absent.json")], ("active", "Backlog", "Backlog")), ([], ("active", "Backlog", "Backlog"))):
                calls, query = fake_linear(states=states)
                with mock.patch.object(linear_ticket, "linear_query", side_effect=lambda t, q, v: user if "user(" in q else query(t, q, v)), \
                        mock.patch.object(linear_ticket, "gh_api", side_effect=lambda p: gh[p]):
                    result, summary, _ = self.run_main(verdict("active", **FAILED_ONCE), {"LINEAR_TOKEN": "tok"}, *read, *extra)
                self.assertEqual((result["verdict"], result["state"], result["moved_to"]), want, extra)
                self.assertEqual("**This is already fixed.**" in result["body"], want[0] == "fixed", extra)
                self.assertEqual("**No fix from me. Needs a person to decide what happens next.**" in result["body"], want[0] == "active", extra)
                self.assertIn(f"- Verdict: **{want[0]}**", summary)

    def test_a_run_without_a_requester_tags_who_the_last_report_was_for(self):
        calls, query = fake_linear()
        user = {"user": {"displayName": "anvesh.puli"}}
        earlier = reports(LastAskedTest.NEW)

        def linear(token, q, variables):
            return user if "user(" in q else earlier if "comments(" in q else query(token, q, variables)
        by_hand = verdict("outdated", evidence=GREEN)
        by_hand["ticket"]["requester"] = ""
        with mock.patch.object(linear_ticket, "linear_query", side_effect=linear):
            result, _, _ = self.run_main(by_hand, {"LINEAR_TOKEN": "tok"})
        self.assertTrue(result["body"].endswith("cc https://linear.app/loft/profiles/second.asker\n"), result["body"])
        with mock.patch.object(linear_ticket, "linear_query", side_effect=linear) as q:
            result, _, _ = self.run_main(verdict("outdated", evidence=GREEN), {"LINEAR_TOKEN": "tok"})
        self.assertTrue(result["body"].endswith(f"cc {WHO}\n"), "the requester of the run wins")
        self.assertFalse(any("comments(" in c[0][1] for c in q.call_args_list), "and the earlier reports are not read")

    def test_with_a_token_it_moves_and_comments(self):
        calls, query = fake_linear()
        user = {"user": {"displayName": "anvesh.puli"}}
        with mock.patch.object(linear_ticket, "linear_query", side_effect=lambda t, q, v: user if "user(" in q else query(t, q, v)):
            result, summary, printed = self.run_main(verdict("outdated", evidence=GREEN), {"LINEAR_TOKEN": "tok"})
        self.assertEqual((result["dry_run"], result["moved_to"], result["comment_url"]), (False, "Canceled", "https://linear.app/c/1"))
        self.assertIn("- Comment: https://linear.app/c/1", summary)
        self.assertEqual(printed, "")


    def test_it_writes_with_the_token_minted_for_the_run(self):
        calls, query = fake_linear()
        tokens = []

        def linear(token, q, v):
            tokens.append(token)
            return {"user": {"displayName": "anvesh.puli"}} if "user(" in q else query(token, q, v)
        env = {"QA_BOT_CLIENT_ID": "client", "QA_BOT_CLIENT_SECRET": "s3cret", "LINEAR_TOKEN": "stored"}
        with mock.patch.object(linear_ticket, "linear_query", side_effect=linear), mock.patch.object(ticket_spec, "mint_token", return_value="minted") as mint:
            result, _, _ = self.run_main(verdict("outdated", evidence=GREEN), env)
        mint.assert_called_once_with("client", "s3cret")
        self.assertEqual((result["dry_run"], result["moved_to"], set(tokens)), (False, "Canceled", {"minted"}))


QA_BOT = "          QA_BOT_CLIENT_ID: ${{ secrets.qa-bot-client-id }}\n          QA_BOT_CLIENT_SECRET: ${{ secrets.qa-bot-client-secret }}\n"


class WorkflowTest(unittest.TestCase):
    def test_active_tickets_reach_the_fixer_and_the_answer_reads_its_answer(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "..", "..", "workflows", "flake-autopilot.yaml")) as f:
            text = f.read()
        fix = text[text.index("  fix:\n"):text.index("  ticket-verdict:\n")]
        self.assertLess(fix.index('--input "$WORK_DIR/agent-input.json" --ticket "$WORK_DIR/ticket.json" --nightly "$WORK_DIR/nightly.json"\n'), fix.index("Start the verification of the PR the agent opened"),
                        "who asked is stamped on the PR before its verification starts, so even its first reply can mention them")
        self.assertIn("(needs.select.outputs.ticket-found != 'true' || needs.select.outputs.verdict == 'active')", fix,
                      "a ticket run fixes only a spec that failed in a nightly, so the fixer has that night's logs")
        job = text[text.index("  ticket-answer:\n"):text.index("  report:\n")]
        self.assertIn("if: ${{ !cancelled() && needs.select.outputs.ticket-found == 'true' }}", job,
                      "a skipped fix job or a failed verdict job does not stop the answer: the ticket hears of a failed run")
        self.assertNotIn("needs.ticket-verdict.result == 'success'", job)
        self.assertNotIn("needs.select.result == 'success'", job, "a select job that crashed after it found the ticket still gets an answer")
        self.assertIn('[ -f "$ticket" ] || ticket="$ARTIFACTS/flake-autopilot-ticket/ticket.json"', job, "the ticket kept right after it was read, when the final upload never happened")
        select = text[text.index("  select:\n"):text.index("  rerun:\n")]
        self.assertLess(select.index("name: flake-autopilot-ticket"), select.index("id: ticket-group"), "the ticket is kept before anything that can crash")
        self.assertIn("if: ${{ !cancelled() && steps.ticket.outputs.ticket-found == 'true' }}\n        uses: actions/upload-artifact", select, "the final upload runs after a crash too")
        self.assertIn("pattern: flake-autopilot-*", job)
        self.assertIn("    permissions:\n      contents: read\n      pull-requests: read\n    steps:\n", job, "a fixed verdict reads the fix PR to tell whether it is released, and the job writes nothing")
        by_name = ("        with:\n          name: flake-autopilot-input\n          path: ${{ runner.temp }}/flake-autopilot/artifacts/flake-autopilot-input\n")
        for name, end in (("  ticket-verdict:\n", "  ticket-answer:\n"), ("  ticket-answer:\n", "  report:\n"), ("  report:\n", None)):
            part = text[text.index(name):text.index(end) if end else len(text)]
            self.assertIn("          pattern: flake-autopilot-*\n", part, name)
            self.assertIn(by_name, part, f"{name.strip()} a pattern that matches one artifact unpacks it without its folder, and a ticket that needs no rerun has only this one")
            self.assertIn('"$ARTIFACTS/flake-autopilot-input/groups.json"', part, name)
        self.assertIn("DRY_RUN: ${{ secrets.qa-bot-client-secret == '' }}", job, "without the QA Bot secret nothing is written")
        self.assertIn(QA_BOT, job)
        self.assertIn('--verdict "$ARTIFACTS/flake-autopilot-verdict/verdict.json" --groups "$ARTIFACTS/flake-autopilot-input/groups.json" --answers-dir "$ARTIFACTS"', job)
        self.assertIn("needs: [select, ticket-verdict, fix]", job)
        self.assertIn("IN_PROGRESS: ${{ needs.select.outputs.ticket-in-progress }}", job)
        self.assertIn('--in-progress "$IN_PROGRESS"', job)
        self.assertIn('--answers-dir "$ARTIFACTS" --ticket "$ticket"', job,
                      "the nightlies a fix the fixer found is checked against come with the ticket's artifact")
        select = text[text.index("  select:\n"):text.index("  rerun:\n")]
        self.assertIn("      ticket-in-progress: ${{ steps.ticket-start.outputs.in-progress || 'false' }}\n", select)
        step = select[select.index("      - name: Move the ticket to In Progress while the fixer works on it"):select.index("      - name: Keep the ticket, its verdict and its group")]
        self.assertIn("if: steps.ticket-group.outputs.verdict == 'active' && steps.ticket-group.outputs.group-count > 0", step, "only when the fixer will run")
        self.assertIn("continue-on-error: true", step, "a Linear failure never stops the run")
        self.assertIn("DRY_RUN: ${{ secrets.qa-bot-client-secret == '' }}", step)
        self.assertIn(QA_BOT, step)
        self.assertNotIn("secrets.linear-token", step, "a step that only writes never gets the stored key")
        self.assertIn('linear_ticket.py" --start "$WORK_DIR/ticket.json"', step)
        read = select[select.index("      - name: Read the ticket and look for its test in the last 30 nightlies"):select.index("      - name: Decide whether the ticket still holds and build its group")]
        self.assertIn(QA_BOT + "          LINEAR_TOKEN: ${{ secrets.linear-token }}\n", read, "the ticket is read as the QA Bot, with the stored key until its secret exists")

    def test_a_merged_fix_pr_starts_the_ticket_move_from_the_base_branch(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "..", "..", "workflows", "flake-autopilot-merged.yaml")) as f:
            text = f.read()
        self.assertIn("      pr-number:\n", text, "the caller keeps the pull_request: closed trigger and passes the merged PR")
        self.assertIn("github.event.pull_request.merged == true && startsWith(github.event.pull_request.head.ref, 'flake-fixer/')", text)
        self.assertIn("ref: ${{ inputs.base-ref }}", text, "the scripts that hold the Linear token never come from the PR")
        self.assertIn(QA_BOT + "          DRY_RUN: ${{ secrets.qa-bot-client-secret == '' }}\n", text)
        self.assertNotIn("secrets.linear-token", text)
        self.assertIn('linear_ticket.py" --repo "$GITHUB_REPOSITORY" --merged-pr "$PR_NUMBER"', text)
        self.assertNotIn("pull-requests: write", text)
        with open(os.path.join(os.path.dirname(__file__), "..", "..", "..", "workflows", "test-flake-autopilot.yaml")) as f:
            self.assertIn("      - '.github/workflows/flake-autopilot-merged.yaml'\n", f.read(), "a change to the workflow runs this suite")

    def test_no_workflow_reads_a_stored_qa_bot_token(self):
        for name in ("flake-autopilot.yaml", "flake-autopilot-verify.yaml", "flake-autopilot-merged.yaml"):
            with open(os.path.join(os.path.dirname(__file__), "..", "..", "..", "workflows", name)) as f:
                text = f.read()
            self.assertNotIn("FLAKE_AUTOPILOT_LINEAR_TOKEN", text, f"{name}: a client-credentials token lasts 30 days and cannot be refreshed")
            self.assertNotIn("linear.app/oauth", text, f"{name}: the token is minted in the script, it never passes through a step output")

if __name__ == "__main__":
    unittest.main()
