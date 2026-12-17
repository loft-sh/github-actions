import email.message
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from datetime import datetime, timezone
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import slack_thread  # noqa: E402
from slack_thread import (find_alert, group_line, handover_text, label_of, main, needs_person_text, nightly_run, pr_states,  # noqa: E402
                          report_text, short_fact, run_started, slack, stop_phrase, stopped_text, team_groups)

ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "..", "..")
SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "slack_thread.py")
VERIFY = os.path.join(ROOT, ".github", "workflows", "flake-autopilot-verify.yaml")
AUTOPILOT = os.path.join(ROOT, ".github", "workflows", "flake-autopilot.yaml")
REPO = "loft-sh/loft-enterprise"
RUN = "https://github.com/loft-sh/loft-enterprise/actions/runs/42538087111"
PR_URL = "https://github.com/loft-sh/loft-enterprise/pull/42"
PR = {"number": 42, "html_url": PR_URL,
      "body": f"Opened by the flake fixer bot after nightly run [42538087111]({RUN}). Draft until a person reviews it.\n\n## Spec\n\n`x`\n"}
TOKEN = "xoxb-test-token"
STARTED = "2026-11-09T00:03:05Z"
STARTED_EPOCH = datetime(2026, 11, 9, 0, 3, 5, tzinfo=timezone.utc).timestamp()
QA = "<!subteam^S0QATEAM>"


def alert(ts, run_url, text="❌ E2E Ginkgo Nightly Tests Failed"):
    """A ci-test-notify post as the history API returns it: an incoming-webhook message with the run URL in a block."""
    return {"type": "message", "subtype": "bot_message", "bot_id": "B08K1KKG6L9", "ts": ts, "text": text,
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": f"Build URL: <{run_url}>\n\nE2E Tests Job: failure"}}]}


def reply(text, ts):
    """A reply the bot itself posted in the thread, as the replies API returns it."""
    return {"type": "message", "subtype": "bot_message", "bot_id": "B08K1KKG6L9", "ts": ts, "text": text}


def page(messages, cursor=""):
    return {"ok": True, "messages": messages, "has_more": bool(cursor), "response_metadata": {"next_cursor": cursor}}


def http_error(code, retry_after=None):
    headers = email.message.Message()
    if retry_after is not None:
        headers["Retry-After"] = str(retry_after)
    return urllib.error.HTTPError("https://slack.com/api/x", code, "nope", headers, None)


class FakeSlack:
    """Answers in order per method; an exception in the queue is raised, the way urlopen raises an HTTPError."""

    def __init__(self, pages, post=None, replies=None):
        self.pages = list(pages)
        self.post = list(post) if isinstance(post, list) else [post or {"ok": True, "ts": "1794200001.000200"}]
        self.replies = {"ok": True, "messages": [{"ts": "parent"}] + (replies or [])}
        self.calls = []

    def __call__(self, url, data, headers):
        method = url.rsplit("/", 1)[1]
        self.calls.append((method, dict(urllib.parse.parse_qsl(data.decode())), headers))
        if method == "conversations.history":
            answer = self.pages.pop(0)
        elif method == "conversations.replies":
            answer = self.replies
        else:
            answer = self.post.pop(0) if len(self.post) > 1 else self.post[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def history(self):
        return [c for c in self.calls if c[0] == "conversations.history"]

    def posts(self):
        return [c for c in self.calls if c[0] == "chat.postMessage"]


def api(path):
    if path == f"repos/{REPO}/pulls/42":
        return PR
    if path == f"repos/{REPO}/actions/runs/42538087111":
        return {"created_at": STARTED}
    raise AssertionError(f"unexpected read {path}")


def run_main(send, env, tmp, extra=()):
    out = os.path.join(tmp, "slack.json")
    summary = os.path.join(tmp, "summary.md")
    with mock.patch.object(slack_thread, "gh_api", api):
        code = main(["--repo", REPO, "--pr", "42", "--out", out, "--summary", summary, *extra], send=send, env=env)
    with open(out) as f:
        result = json.load(f)
    text = open(summary).read() if os.path.exists(summary) else ""
    return code, result, text


class RefusedPrTest(unittest.TestCase):
    def test_a_pr_the_label_step_refused_is_flagged_and_never_promised(self):
        a = {"label": "feature: a", "result": {"classification": "flaky", "action_taken": "pr", "pr_url": f"https://github.com/{REPO}/pull/42", "pr_accepted": False,
                                              "pr_rejected": "not the bot's open draft on its branch", "reason": "x", "escalated": False}}
        kind, text = slack_thread.group_verdict(a, {}, REPO)
        self.assertEqual(kind, "attention")
        self.assertEqual(text, f"• *a* → fix claimed in <https://github.com/{REPO}/pull/42|PR #42>, not the bot's open draft on its branch, so it was not verified. A person should look")
        a["result"]["pr_accepted"] = True
        self.assertEqual(slack_thread.group_verdict(a, {}, REPO)[0], "pending", "an accepted PR is still being verified")


class NightlyRunTest(unittest.TestCase):
    def test_the_bot_s_first_line_names_the_run_and_any_run_link_is_the_fallback(self):
        self.assertEqual(nightly_run(PR["body"]), ("42538087111", RUN))
        self.assertEqual(nightly_run(f"see {RUN}/job/5 and more"), ("42538087111", RUN))
        self.assertEqual(nightly_run("no run here"), (None, None))
        self.assertEqual(nightly_run(None), (None, None))

    def test_the_search_window_starts_when_the_nightly_started(self):
        with mock.patch.object(slack_thread, "gh_api", api):
            self.assertEqual(run_started(REPO, "42538087111"), 1794182585.0)
        with mock.patch.object(slack_thread, "gh_api", lambda path: {}):
            self.assertEqual(run_started(REPO, "1"), 0)


class FindAlertTest(unittest.TestCase):
    def test_a_newer_message_with_the_same_run_url_does_not_take_the_reply(self):
        failed = alert("1.0", RUN)
        passed = alert("2.0", RUN, text="✅ E2E Ginkgo Nightly Tests Success")
        person = {"type": "message", "ts": "3.0", "user": "U1", "text": f"re-running <{RUN}>"}
        self.assertEqual(find_alert(TOKEN, "C1", RUN, 0, FakeSlack([page([person, passed, failed])])), "1.0")
        self.assertIsNone(find_alert(TOKEN, "C1", RUN, 0, FakeSlack([page([person])])))

    def test_the_alert_is_found_past_the_first_page_and_a_longer_run_id_with_the_same_prefix_is_not_it(self):
        send = FakeSlack([page([alert("3.0", RUN + "0")], cursor="c2"), page([alert("2.0", RUN), alert("1.0", RUN + "9")])])
        self.assertEqual(find_alert(TOKEN, "C1", RUN, STARTED_EPOCH, send), "2.0")
        first, second = send.history()
        self.assertEqual(first[1], {"channel": "C1", "limit": "200", "oldest": "1794182585.000000"})
        self.assertEqual(second[1]["cursor"], "c2")
        self.assertEqual(first[2]["Authorization"], f"Bearer {TOKEN}")

    def test_the_search_stops_at_the_last_page_and_after_five_pages(self):
        send = FakeSlack([page([alert("3.0", RUN + "0")])])
        self.assertIsNone(find_alert(TOKEN, "C1", RUN, 0, send))
        self.assertEqual(len(send.history()), 1)
        send = FakeSlack([page([], cursor=f"c{i}") for i in range(9)])
        self.assertIsNone(find_alert(TOKEN, "C1", RUN, 0, send))
        self.assertEqual(len(send.history()), 5)

    def test_a_slack_error_is_raised_with_its_name_and_without_the_token(self):
        send = FakeSlack([{"ok": False, "error": "not_in_channel"}])
        with self.assertRaises(RuntimeError) as cm:
            find_alert(TOKEN, "C1", RUN, 0, send)
        self.assertIn("not_in_channel", str(cm.exception))
        self.assertNotIn(TOKEN, str(cm.exception))


class RetryTest(unittest.TestCase):
    def post(self, answers):
        waits = []
        send = FakeSlack([], post=answers)
        with mock.patch.object(slack_thread.time, "sleep", waits.append):
            answer = slack(TOKEN, "chat.postMessage", {"channel": "C1"}, send)
        return answer, waits, len(send.calls)

    def test_a_rate_limit_waits_what_slack_asks_and_a_server_error_waits_a_moment_then_the_call_succeeds(self):
        answer, waits, calls = self.post([http_error(429, retry_after=2), http_error(503), {"ok": True, "ts": "9"}])
        self.assertEqual((answer["ts"], waits, calls), ("9", [2.0, 2], 3))
        answer, waits, calls = self.post([{"ok": False, "error": "ratelimited"}, {"ok": True, "ts": "8"}])
        self.assertEqual((answer["ts"], waits, calls), ("8", [1], 2))

    def test_the_retry_after_header_is_capped_and_a_missing_one_falls_back_to_the_fixed_wait(self):
        _, waits, _ = self.post([http_error(429, retry_after=600), {"ok": True}])
        self.assertEqual(waits, [30])
        _, waits, _ = self.post([http_error(429), {"ok": True}])
        self.assertEqual(waits, [1])

    def test_a_client_error_is_not_retried_and_the_third_failure_is_final(self):
        with self.assertRaises(RuntimeError) as cm:
            self.post([http_error(403), {"ok": True}])
        self.assertEqual(str(cm.exception), "chat.postMessage failed: HTTP 403")
        with self.assertRaises(RuntimeError) as cm:
            self.post([http_error(503), http_error(503), http_error(503), {"ok": True}])
        self.assertEqual(str(cm.exception), "chat.postMessage failed: HTTP 503")
        with self.assertRaises(RuntimeError):
            self.post([{"ok": False, "error": "ratelimited"}] * 3 + [{"ok": True}])


class TextTest(unittest.TestCase):
    def test_the_short_group_name_is_the_last_word_of_the_label_or_filter(self):
        self.assertEqual(label_of("feature: containsAny kubectl-shell"), "kubectl-shell")
        self.assertEqual(label_of("node-provider: metal3"), "metal3")
        self.assertEqual(label_of("feature:kubectl-shell"), "kubectl-shell", "the report passes the group label, no space after the colon")
        self.assertEqual(label_of("node-profiles"), "node-profiles")
        self.assertEqual(label_of(""), "the group")

    def test_the_hand_over_and_the_needs_a_person_lines(self):
        pr = f"<{PR_URL}|PR #42>"
        self.assertEqual(handover_text("feature: containsAny kubectl-shell", PR_URL, 3, "S0QATEAM", asked="team `eng-qa`"),
                         f"✅ *kubectl-shell* · {pr} is ready for review\n\n• 3 feature runs green\n• PR checks green\n• Review requested from team `eng-qa`\n\n{QA}")
        self.assertEqual(handover_text("", PR_URL, 0, ""), f"✅ *the group* · {pr} is ready for review\n\n• Feature runs green\n• PR checks green\n\n@qa-team")
        self.assertEqual(handover_text("feature: x", PR_URL, 3, "S0QATEAM", marked_ready=False),
                         f"🙋 *x* · {pr} is verified but still a draft\n\n• 3 feature runs green\n• PR checks green\n• The bot could not mark it ready, a person has to\n\n{QA}")
        self.assertEqual(handover_text("feature: x", PR_URL, 3, "S0QATEAM", ["Cursor Bugbot"]),
                         f"✅ *x* · {pr} is ready for review\n\n• 3 feature runs green\n• ⚠️ Cursor Bugbot did not end green after the ready flip, please look\n\n{QA}")
        self.assertEqual(handover_text("feature: x", PR_URL, 3, "S0QATEAM", unread=True),
                         f"✅ *x* · {pr} is ready for review\n\n• 3 feature runs green\n• ⚠️ The checks after the ready flip could not be read, please look\n\n{QA}")
        self.assertEqual(handover_text("feature: x", PR_URL, 3, "", unrelated=[{"n": 3, "specs": ["Fleet Grafana bounds"]}]),
                         f"✅ *x* · {pr} is ready for review\n\n• The fixed spec passed in all 3 feature runs\n• PR checks green\n"
                         "• ⚠️ Run 3 failed on a spec outside this fix: `Fleet Grafana bounds`, the fixed spec passed in every run\n\n@qa-team",
                         "no 'feature runs green' next to a run that failed")
        self.assertIn("• ⚠️ Run 3 failed on `Fleet Grafana scopes`, then on `Fleet Grafana bounds`, all outside this fix; the fixed spec passed in every run",
                      handover_text("feature: x", PR_URL, 3, "", unrelated=[{"n": 3, "specs": ["Fleet Grafana bounds"], "first_specs": ["Fleet Grafana scopes"]}]))
        self.assertEqual(needs_person_text("node-profiles", PR_URL, ["A spec this PR does not touch failed in run 3: `Fleet`", "The fixed spec passed in all 3 runs"], "S0QATEAM",
                                           "re-run the verification, or mark it ready if the failure is not in this fix", PR_URL + "#issuecomment-5"),
                         f"🙋 *node-profiles* · {pr} needs a person\n\n• A spec this PR does not touch failed in run 3: `Fleet`\n• The fixed spec passed in all 3 runs\n\n"
                         f"Next: re-run the verification, or mark it ready if the failure is not in this fix. Details in the <{PR_URL}#issuecomment-5|PR comment>.\n{QA}")
        self.assertEqual(needs_person_text("node-profiles", PR_URL, "the PR-suite check stayed red after one re-run.", "S0QATEAM"),
                         f"🙋 *node-profiles* · {pr} needs a person\n\n• the PR-suite check stayed red after one re-run\n\nDetails in the <{PR_URL}|PR comment>.\n{QA}",
                         "an older verify.json with one reason string still reads")

    def test_the_team_groups_variable_and_the_stop_phrases(self):
        self.assertEqual(team_groups("ENGPLAT=S0PLAT, engcp=S0CP,,bad"), {"ENGPLAT": "S0PLAT", "ENGCP": "S0CP"})
        self.assertEqual(team_groups(""), {})
        self.assertEqual(stop_phrase("suite-failure: the platform never became ready"), "suite-level failure (the platform never became ready), not spec flakes")
        self.assertEqual(stop_phrase("too-many-failures: 12 specs failed, limit 8"), "too many failures (12 specs failed, limit 8), that is infra, not flakes")
        self.assertEqual(stop_phrase("no-failures"), "the run failed outside the specs, nothing to fix")
        self.assertEqual(stop_phrase("something else"), "something else")

    def test_one_report_line_per_outcome(self):
        teams = {"ENGPLAT": "S0PLAT"}
        pr = {"label": "feature: kubectl-shell", "result": {"classification": "flaky", "action_taken": "pr", "pr_url": PR_URL, "reason": "Rule 2."}}
        bug = {"label": "integration: argocd", "result": {"classification": "bug", "action_taken": "ticket", "escalated": True, "owner_team": "ENGPLAT",
                                                        "ticket_url": "https://linear.app/loft/issue/ENGQA-2114/x", "root_cause": "Platform restart marks a healthy app InvalidConnector until a retry. More."}}
        unclear = {"label": "node-profiles", "result": {"classification": "unclear", "action_taken": "ticket", "escalated": True,
                                                     "ticket_url": "https://linear.app/loft/issue/ENGQA-2098/x", "root_cause": "A taint was dropped"}}
        linked = {"label": "node-profiles", "result": {"classification": "unclear", "action_taken": "none", "escalated": False,
                                                    "ticket_url": "https://linear.app/loft/issue/ENGQA-2098/x", "reason": "Rule 3 applies."}}
        reopened = dict(linked, result=dict(linked["result"], escalated=True))
        infra = {"label": "node-provider: metal3", "result": {"classification": "infra", "action_taken": "none", "root_cause": "Ironic could not reach cloud-images.ubuntu.com. Then more."}}
        handled = {"label": "feature: x", "result": {"classification": "flaky", "action_taken": "none", "reason": "Rule 1. Commit abc fixed it."}}
        missing = {"label": "feature: y", "result": None}
        self.assertEqual(group_line(pr, teams, REPO), f"• *kubectl-shell* → fix written, <{PR_URL}|PR #42> is being verified")
        self.assertEqual(group_line(bug, teams, REPO), "• *argocd* → product bug, filed <https://linear.app/loft/issue/ENGQA-2114/x|ENGQA-2114> for <!subteam^S0PLAT>. Platform restart marks a healthy app InvalidConnector until a retry")
        self.assertEqual(group_line(unclear, teams, REPO), "• *node-profiles* → could not decide, flaky or bug, filed <https://linear.app/loft/issue/ENGQA-2098/x|ENGQA-2098>. A taint was dropped")
        self.assertEqual(group_line(linked, teams, REPO), "• *node-profiles* → already tracked in <https://linear.app/loft/issue/ENGQA-2098/x|ENGQA-2098>, nothing new filed")
        self.assertEqual(group_line(reopened, teams, REPO), "• *node-profiles* → already tracked in <https://linear.app/loft/issue/ENGQA-2098/x|ENGQA-2098>, a person should look, Rule 3 applies.")
        tracked = "https://linear.app/loft/issue/ENGPLAT-7/x"
        owned = dict(reopened, result=dict(reopened["result"], ticket_url=tracked))
        self.assertEqual(group_line(owned, teams, REPO), f"• *node-profiles* → already tracked in <{tracked}|ENGPLAT-7> for <!subteam^S0PLAT>, a person should look, Rule 3 applies.",
                         "a question for the team that owns the tracked issue tags that team, as a newly filed issue does")
        self.assertNotIn("subteam", group_line(dict(owned, result=dict(owned["result"], escalated=False)), teams, REPO), "nothing new and nobody asked: no team is pinged for it every night")
        self.assertIn("|ENGQA-2098> for <!subteam^S0PLAT>, a person should look", group_line(dict(reopened, result=dict(reopened["result"], owner_team="engplat")), teams, REPO),
                      "the team the fixer names wins over the team the issue sits in")
        self.assertIn("|ENGPLAT-7> for <!subteam^S0PLAT>, a person should look", group_line(dict(owned, result=dict(owned["result"], owner_team="ENGSEC")), teams, REPO),
                      "a named team without a Slack group falls back to the issue's team")
        self.assertNotIn("subteam", group_line(owned, {}, REPO), "without the team groups variable the line stays as it was")
        asked = dict(reopened, result=dict(reopened["result"], root_cause="A taint was dropped", reason="Platform should say whether the proxy keeps an early denial for five minutes. More."))
        self.assertTrue(group_line(asked, teams, REPO).endswith(", a person should look, Platform should say whether the proxy keeps an early denial for five minutes."),
                        "the question for the owning team is in the reason, not in the root cause")
        after = dict(asked, result=dict(asked["result"], reason="ENGAPPS-1221 already tracks this symptom. Should Platform say whether the proxy keeps an early denial for five minutes?"))
        self.assertTrue(group_line(after, teams, REPO).endswith(", a person should look, Should Platform say whether the proxy keeps an early denial for five minutes?"),
                        "the question reaches Slack when it comes after the sentence that links the ticket")
        weighed = dict(asked, result=dict(asked["result"], reason="ENGAPPS-1221 already tracks this symptom. Platform should say whether the proxy keeps an early denial. More."))
        self.assertTrue(group_line(weighed, teams, REPO).endswith(", a person should look, Platform should say whether the proxy keeps an early denial."),
                        "without a question mark, the sentence that weighs something is the question")
        self.assertEqual(group_line(infra, teams, REPO), "• *metal3* → infra, Ironic could not reach cloud-images.ubuntu.com. Nothing filed")
        self.assertEqual(group_line(handled, teams, REPO), "• *x* → already handled, Rule 1. Nothing filed")
        self.assertEqual(group_line(missing, teams, REPO), "• *y* → no answer, the fixer step failed, see the run")
        unmapped = group_line(dict(bug, result=dict(bug["result"], owner_team="ENGCP")), teams, REPO)
        self.assertIn("|ENGQA-2114>. Platform restart", unmapped, "no Slack group for the team: the issue key already names it")
        self.assertNotIn("subteam", unmapped)
        self.assertIn("|ENGQA-2098>. A taint", group_line(unclear, teams, REPO), "no owning team: nothing between the issue and the fact")
        self.assertIn("|ENGAPPS-1214> for <!subteam^S0APPS>", group_line(dict(bug, result=dict(bug["result"], owner_team="ENGAPPS", ticket_url="https://linear.app/loft/issue/ENGAPPS-1214/x")), {"ENGAPPS": "S0APPS"}, REPO),
                      "a ticket in the owning team is linked like one in ENGQA")

    def test_a_line_tags_every_team_it_is_for_once(self):
        teams = {"ENGPLAT": "S0PLAT", "ENGCP": "S0CP", "ENGAPPS": "S0APPS"}
        tracked = {"label": "integration: fleet-observability", "result": {
            "classification": "unclear", "action_taken": "none", "escalated": True, "ticket_url": "https://linear.app/loft/issue/ENGAPPS-1221/x",
            "reason": "Rule 3: ENGAPPS-1221 already tracks this. Question for Platform (ENGPLAT): does the query proxy keep the early 403 for five minutes?"}}
        self.assertIn("|ENGAPPS-1221> for <!subteam^S0PLAT> <!subteam^S0APPS>, a person should look, Question for Platform (ENGPLAT): does the query proxy keep",
                      group_line(tracked, teams, REPO), "the team that is asked and the team that owns the story both hear of it")
        same = dict(tracked, result=dict(tracked["result"], owner_team="ENGAPPS", reason="Question for Apps (ENGAPPS): is the cache positive only? See ENGAPPS for more."))
        self.assertEqual(group_line(same, teams, REPO).count("<!subteam^"), 1, "one team, named three ways, is tagged once")
        by_issue_id = dict(tracked, result=dict(tracked["result"], reason="Does ENGPLAT-736 still hold, the proxy never caches a denial?"))
        self.assertIn("|ENGAPPS-1221> for <!subteam^S0APPS>, a person should look", group_line(by_issue_id, teams, REPO), "an issue id in the question names an issue, not a team that is asked")
        late = "The fix waits for the review before the first query, and it holds in three runs, but one thing is open that only the owning team can say, so a person is asked here " * 2
        far = dict(tracked, result=dict(tracked["result"], reason=late + "which is a question for Control Plane (ENGCP), is that right?"))
        self.assertIn("for <!subteam^S0CP> <!subteam^S0APPS>, a person should look", group_line(far, teams, REPO), "the team is found in the whole question, also past the cut of the line")
        filed = {"label": "feature: file-logging", "result": {"classification": "bug", "action_taken": "ticket", "escalated": True, "ticket_url": "https://linear.app/loft/issue/ENGCP-2119/x", "root_cause": "Helm's detail is dropped"}}
        self.assertIn("product bug, filed <https://linear.app/loft/issue/ENGCP-2119/x|ENGCP-2119> for <!subteam^S0CP>. Helm's detail is dropped", group_line(filed, teams, REPO),
                      "a new story without a named owner tags the team it was filed in")
        pr = {"label": "feature: x", "result": {"classification": "flaky", "action_taken": "pr", "pr_url": PR_URL, "escalated": True, "reason": "Fix ready. Question for Platform (ENGPLAT): is the 30s limit meant to stay?"}}
        self.assertIn(f"<{PR_URL}|PR #42> is being verified, and a person is needed (<!subteam^S0PLAT>): Question for Platform (ENGPLAT): is the 30s limit meant to stay?", group_line(pr, teams, REPO),
                      "a fix that comes with a question for a team tags that team")
        self.assertIn("and a person is needed (<!subteam^S0CP>): ", group_line(dict(pr, result=dict(pr["result"], owner_team="engcp", reason="Fix ready. Is the limit meant to stay?")), teams, REPO))
        self.assertIn("and a person is needed: Is the limit meant to stay?", group_line(dict(pr, result=dict(pr["result"], reason="Fix ready. Is the limit meant to stay?")), teams, REPO), "no team named: nobody is tagged")
        self.assertNotIn("subteam", group_line(dict(pr, result=dict(pr["result"], escalated=False)), teams, REPO), "a fix without a question pings no team")

    def test_a_question_and_an_issue_reach_their_teams_on_every_kind_of_line(self):
        teams = {"ENGPLAT": "S0PLAT", "ENGAPPS": "S0APPS"}
        apps_issue, question = "https://linear.app/loft/issue/ENGAPPS-1221/x", "Question for Platform (ENGPLAT): does the query proxy keep the early 403 for five minutes?"
        both = "<!subteam^S0APPS> <!subteam^S0PLAT>"
        filed = {"label": "integration: fleet-observability", "result": {"classification": "unclear", "action_taken": "ticket", "escalated": True, "owner_team": "ENGAPPS",
                                                                        "ticket_url": apps_issue, "root_cause": "The admin is refused for five minutes", "reason": "Rule 5. " + question}}
        self.assertIn(f"filed <{apps_issue}|ENGAPPS-1221> for {both}. The admin is refused", group_line(filed, teams, REPO), "a filed issue with a question for another team tags that team too")
        fix = {"label": "integration: fleet-observability", "result": {"classification": "flaky", "action_taken": "pr", "pr_url": PR_URL, "escalated": True,
                                                                      "ticket_url": apps_issue, "reason": "Fix ready, ENGAPPS-1221 tracks it. " + question}}
        asked = f" (<!subteam^S0PLAT> <!subteam^S0APPS>): {question}"
        self.assertEqual(slack_thread.group_entry(fix, teams, REPO), ("attention", f"• *fleet-observability* → fix written, <{PR_URL}|PR #42> is being verified, and a person is needed" + asked),
                         "a fix that covers an issue tags the issue's team next to the team that is asked")
        self.assertEqual(slack_thread.group_entry(fix, teams, REPO, {"42": "verified"}), ("attention", f"• *fleet-observability* → fix written, <{PR_URL}|PR #42> is verified, see above, and a person is needed" + asked),
                         "a verification that answered first keeps its status and still passes the question on")
        self.assertEqual(slack_thread.group_entry(fix, teams, REPO, {"42": "needs-person"}), ("attention", f"• *fleet-observability* → fix written, <{PR_URL}|PR #42> needs a person, see above, also for a question" + asked))
        plain = dict(fix, result=dict(fix["result"], escalated=False))
        self.assertEqual(slack_thread.group_entry(plain, teams, REPO, {"42": "verified"}), ("quiet", f"• *fleet-observability* → fix written, <{PR_URL}|PR #42> is verified, see above"), "no question: as before")
        self.assertEqual(slack_thread.group_entry(plain, teams, REPO, {"42": "needs-person"}), ("attention", f"• *fleet-observability* → fix written, <{PR_URL}|PR #42> needs a person, see above"))
        group = {"label": "integration: fleet-observability", "specs": [{"full_name": "Fleet a"}]}
        report = report_text(RUN, [group], [fix], "https://x/run", "S0QA", teams, repo=REPO, states={"42": "verified"})
        self.assertNotIn("No action needed.", report, "a question for a team is something to act on, also after the fix is verified")
        self.assertIn("cc <!subteam^S0QA>", report, "QA stays in cc")
        self.assertEqual(slack_thread.pr_states([{"bot_id": "B1", "text": report}]), {}, "the report is no verification reply: the state of a PR is still read from the replies alone")
        self.assertEqual(slack_thread.asked_teams("ENGPLAT owns the proxy. Does ENGAPPS cache it?\nIs that right for ENGPLAT?", teams), ["ENGAPPS", "ENGPLAT"], "only sentences that ask, every one of them")
        self.assertEqual(slack_thread.asked_teams("ENGPLAT should say whether the proxy keeps the denial.", teams), [], "a sentence that asks nothing names no team that is asked")

    def test_a_fix_with_a_question_for_a_person_is_an_attention_line_with_the_question(self):
        asked = {"label": "integration: fleet-observability", "result": {"classification": "flaky", "action_taken": "pr", "pr_url": PR_URL, "escalated": True,
                                                                        "root_cause": "The admin queries before RBAC allows it.",
                                                                        "reason": "Platform should say whether the query proxy keeps an early denial for five minutes. More."}}
        kind, text = slack_thread.group_entry(asked, {}, REPO)
        self.assertEqual(kind, "attention")
        self.assertEqual(text, f"• *fleet-observability* → fix written, <{PR_URL}|PR #42> is being verified, and a person is needed: "
                               "Platform should say whether the query proxy keeps an early denial for five minutes.")
        self.assertEqual(slack_thread.group_entry(dict(asked, result=dict(asked["result"], escalated=False)), {}, REPO)[0], "pending")
        after = dict(asked, result=dict(asked["result"], reason="ENGAPPS-1221 already tracks this. Should Platform add the admin Team's role binding before the key is issued?"))
        self.assertTrue(slack_thread.group_entry(after, {}, REPO)[1].endswith("a person is needed: Should Platform add the admin Team's role binding before the key is issued?"),
                        "the question is kept whole, after the ticket sentence")
        self.assertEqual(slack_thread.group_entry(dict(asked, result=dict(asked["result"], reason="")), {}, REPO)[1].split("needed: ")[1], "see the run.")

    def test_the_line_says_how_often_the_spec_failed_and_what_already_tracks_it(self):
        fleet = "Fleet Observability Grafana Integration bounds a tenant's metrics queries to what the tenant can see"
        group = {"label": "integration: fleet-observability", "specs": [{"full_name": fleet, "fails_in_window": 3, "history": ["failed"] * 3 + ["passed"] * 11},
                                                                        {"full_name": "other", "fails_in_window": 1, "history": ["failed"] + ["passed"] * 13}]}
        pr = {"label": group["label"], "result": {"classification": "flaky", "action_taken": "pr", "pr_url": PR_URL, "reason": "Rule 2."}}
        line = f"• *fleet-observability* → fix written, <{PR_URL}|PR #42> is being verified"
        tracked = {"specs": {fleet: {"flags": {"open_issue": "ENGAPPS-1221", "unclear_open": True},
                                     "issues": [{"id": "ENGAPPS-1221", "url": "https://linear.app/loft/issue/ENGAPPS-1221/x", "created_at": "2026-11-13T02:36:36Z"}]}}}
        self.assertEqual(group_line(pr, {}, REPO, group=group, known=tracked),
                         line + " · failed 3 of the last 14 nights · <https://linear.app/loft/issue/ENGAPPS-1221/x|ENGAPPS-1221> open since Nov 13")
        declined = {"specs": {fleet: {"flags": {"declined_fix": 9653}, "issues": []}}}
        self.assertEqual(group_line(pr, {}, REPO, group=group, known=declined), line + " · failed 3 of the last 14 nights · an earlier fix, PR #9653, was declined")
        merged = {"specs": {fleet: {"flags": {"merged_fix": 9500}, "issues": []}}}
        self.assertTrue(group_line(pr, {}, REPO, group=group, known=merged).endswith(" · an earlier fix, PR #9500, was merged"))
        undated = {"specs": {fleet: {"flags": {"open_issue": "ENGQA-1"}, "issues": [{"id": "ENGQA-1", "url": ""}]}}}
        self.assertTrue(group_line(pr, {}, REPO, group=group, known=undated).endswith(" · ENGQA-1 is open"))
        self.assertEqual(group_line(pr, {}, REPO, group=group), line + " · failed 3 of the last 14 nights", "no lookup: the history alone")
        self.assertEqual(group_line(pr, {}, REPO, group={"label": group["label"], "specs": [{"full_name": fleet}]}, known=tracked),
                         line + " · <https://linear.app/loft/issue/ENGAPPS-1221/x|ENGAPPS-1221> open since Nov 13", "no history: the ticket alone")
        self.assertEqual(group_line(pr, {}, REPO), line, "nothing known: the line as before")
        linked = {"label": group["label"], "result": {"classification": "unclear", "action_taken": "none", "escalated": False,
                                                    "ticket_url": "https://linear.app/loft/issue/ENGAPPS-1221/x", "reason": "Rule 3."}}
        self.assertEqual(group_line(linked, {}, REPO, group=group, known=tracked),
                         "• *fleet-observability* → already tracked in <https://linear.app/loft/issue/ENGAPPS-1221/x|ENGAPPS-1221>, nothing new filed · failed 3 of the last 14 nights",
                         "the verdict already links the ticket: no second mention")
        prefix = {"specs": {fleet: {"flags": {"open_issue": "ENGAPPS-12"}, "issues": [{"id": "ENGAPPS-12", "url": ""}]}}}
        self.assertTrue(group_line(linked, {}, REPO, group=group, known=prefix).endswith(" · ENGAPPS-12 is open"),
                        "ENGAPPS-12 is not ENGAPPS-1221: the verdict's ticket does not hide a ticket whose id it starts with")
        failed = {"specs": {fleet: {"flags": {"product_bug_open": False, "unclear_open": False, "linear_failed": True}, "issues": []}}}
        self.assertEqual(group_line(pr, {}, REPO, group=group, known=failed), line + " · failed 3 of the last 14 nights · the ticket lookup failed, check Linear by hand")
        mixed = {"specs": {fleet: failed["specs"][fleet], "other": {"flags": {"open_issue": "ENGQA-9"}, "issues": [{"id": "ENGQA-9", "url": ""}]}}}
        self.assertTrue(group_line(pr, {}, REPO, group=group, known=mixed).endswith(" · ENGQA-9 is open"), "a later spec's ticket beats an earlier spec's failed lookup")
        after_declined = {"specs": {fleet: {"flags": {"declined_fix": 9653}, "issues": []}, "other": {"flags": {"open_issue": "ENGQA-9"}, "issues": [{"id": "ENGQA-9", "url": ""}]}}}
        self.assertTrue(group_line(pr, {}, REPO, group=group, known=after_declined).endswith(" · ENGQA-9 is open"), "and an earlier spec's declined PR")
        text = report_text("1", [group], [pr], "u", "", {}, repo=REPO, known=tracked)
        self.assertIn("failed 3 of the last 14 nights · <https://linear.app/loft/issue/ENGAPPS-1221/x|ENGAPPS-1221> open since Nov 13", text)

    def test_a_release_run_line_says_what_the_release_branch_has_of_the_fix(self):
        fix = lambda n: f"<https://github.com/{REPO}/pull/{n}|PR #{n}>"  # noqa: E731
        base = {"classification": "flaky", "action_taken": "none", "escalated": False, "root_cause": "The patch races the controller"}
        states = {"9100": {"state": "in-run"}, "9200": {"state": "after-run", "backport": 9210, "backport_url": f"https://github.com/{REPO}/pull/9210"},
                  "9300": {"state": "backport-open", "backport": 9310, "backport_url": f"https://github.com/{REPO}/pull/9310"},
                  "9400": {"state": "needs-backport"}, "9500": {"state": "not-merged"}, "9700": {"state": "after-run"}}
        rel = FakeLine(states=states)
        line = lambda result: slack_thread.release_line({"label": "feature: deletion", "result": result}, {"ENGCP": "S0CP"}, REPO, rel)  # noqa: E731
        for number, kind, text in (
                ("9100", "attention", f"{fix(9100)} is already in this run's commit and the spec still failed, so that fix did not hold. A person should look. Details on the run page"),
                ("9200", "quiet", f"fixed by {fix(9200)}, which reached `release-5.0` after this run's commit with {fix(9210)}. The next tag has it"),
                ("9700", "quiet", f"fixed by {fix(9700)}, which reached `release-5.0` after this run's commit. The next tag has it"),
                ("9300", "attention", f"fixed on main by {fix(9300)}. Backport {fix(9310)} to `release-5.0` is open, not merged yet"),
                ("9400", "attention", f"fixed on main by {fix(9400)}, not in `release-5.0`. Needs a backport"),
                ("9500", "attention", f"a fix is open in {fix(9500)}, not merged on main yet"),
                ("9600", "attention", f"fixed on main by {fix(9600)}, I could not check whether `release-5.0` has it")):  # still a pull request link
            self.assertEqual(line({**base, "fixed_by": f"https://github.com/{REPO}/pull/{number}"}), (kind, text), number)
        self.assertEqual(line({**base, "fixed_by": "abc1234def"})[1],
                         f"fixed on main by <https://github.com/{REPO}/commit/abc1234def|commit abc1234def>, I could not check whether `release-5.0` has it")
        self.assertEqual(rel.asked[-1], ("commit", "abc1234def"))
        self.assertEqual(line({**base, "fixed_by": "#9400", "unsure": "I could not read the logs."}), ("attention", f"fixed on main by {fix(9400)}, not in `release-5.0`. Needs a backport"),
                         "the reason and what the fixer is not sure about are on the run page, not in the line")

    def test_a_release_run_calls_a_spec_fixed_only_from_fixed_by_and_shows_a_fix_the_reason_names(self):
        rel = FakeLine(states={"9500": {"state": "after-run"}})
        answer = {"classification": "flaky", "action_taken": "none", "escalated": False, "fixed_by": "", "root_cause": "The patch races the controller",
                  "reason": "Rule 1. Already fixed by PR #9500 on main."}
        line = lambda result, line_rel=rel: slack_thread.release_line({"label": "feature: deletion", "result": result}, {}, REPO, line_rel)  # noqa: E731
        check = f"The reason names <https://github.com/{REPO}/pull/9500|PR #9500> as a fix: please check it"
        self.assertEqual(line(answer), ("attention", f"flaky test, no fix on main yet. {check}. Details on the run page"),
                         "prose can name an older pull request for another failure; only `fixed_by` makes a release line say the next tag has the fix")
        self.assertEqual(rel.asked, [], "the release state of a fix nobody put in `fixed_by` is not looked up")
        self.assertEqual(line({**answer, "fixed_by": "#9500"}), ("quiet", f"fixed by <https://github.com/{REPO}/pull/9500|PR #9500>, which reached `release-5.0` after this run's commit. "
                                                                         "The next tag has it"), "the same fix in `fixed_by` is the fix")
        for cls in ("bug", "unclear"):
            self.assertTrue(line({**answer, "classification": cls})[1].endswith(f"no issue filed. {check}. A person should look. Details on the run page"), cls)
        self.assertIn("commit/abc1234def|commit abc1234def>", line({**answer, "reason": "Covered by commit abc1234def on main."})[1])
        self.assertEqual(line({**answer, "reason": "Rule 2. The regression in PR #9500 broke the wait."}), ("attention", "flaky test, no fix on main yet"),
                         "a pull request named as the cause is no fix")
        failed = FakeLine()
        named = {**answer, "fixed_by": f"https://github.com/{REPO}/pull/9500", "reason": "Rule 1."}
        self.assertEqual(line(named, failed)[1], f"fixed on main by <https://github.com/{REPO}/pull/9500|PR #9500>, I could not check whether `release-5.0` has it",
                         "a lookup that failed knows nothing but `unknown`; the line still links the pull request, not `commit 9500`")
        self.assertNotIn("/commit/", line({**named, "fixed_by": "#9500"}, failed)[1])
        self.assertEqual(slack_thread.handled_ref("Covered by commit abc1234def on main.", REPO), ("commit", "abc1234def"))

    def test_a_release_infra_line_never_takes_a_fix_from_the_reason(self):
        rel = FakeLine(states={"123": {"state": "after-run"}})
        infra = {"classification": "infra", "action_taken": "none", "escalated": False, "fixed_by": "", "root_cause": "The runner lost its network",
                 "reason": "Rule 6. PR #123 fixed the runner image."}
        line = lambda result: slack_thread.release_line({"label": "feature: x", "result": result}, {}, REPO, rel)  # noqa: E731
        self.assertEqual(line(infra), ("attention", f"infra, nothing filed. The reason names <https://github.com/{REPO}/pull/123|PR #123> as a fix: please check it. "
                                                    "Details on the run page"), "the usual infra line called PR #123 `a fix is pending` from the reason and stayed quiet")
        self.assertEqual(rel.asked, [])
        plain = {**infra, "reason": "Rule 6. The runner lost its network."}
        self.assertEqual(line(plain), ("quiet", "infra, nothing filed"), "an infra failure with nothing to check is no action for QA, as on main")
        self.assertEqual(line({**plain, "escalated": True})[0], "attention")
        self.assertIn("which reached `release-5.0` after this run's commit", line({**infra, "fixed_by": "#123"})[1], "an infra fix in `fixed_by` gets its release state like any other")
        self.assertEqual(slack_thread.group_entry({"label": "feature: x", "result": infra}, {}, REPO)[1],
                         f"• *x* → infra, The runner lost its network. A fix is pending in <https://github.com/{REPO}/pull/123|PR #123>, nothing filed", "a run on main is unchanged")

    def test_a_pull_request_the_reason_calls_unrelated_is_never_the_fix(self):
        reason = "Rule 2. The readiness poll timed out. PR #123 fixed a merge conflict, which is unrelated to this timeout."
        answer = {"classification": "flaky", "action_taken": "none", "escalated": False, "fixed_by": "", "root_cause": "The readiness poll timed out", "reason": reason}
        rel = FakeLine(states={"123": {"state": "after-run"}})
        check = f". The reason names <https://github.com/{REPO}/pull/123|PR #123> as a fix: please check it. Details on the run page"
        for said in (reason, "PR #123 fixed a merge conflict. That fix is unrelated to this timeout.", "PR #123 fixed a merge conflict."):
            self.assertEqual(slack_thread.release_line({"label": "feature: x", "result": {**answer, "reason": said}}, {}, REPO, rel),
                             ("attention", "flaky test, no fix on main yet" + check),
                             f"{said}: the unrelated word can sit in any sentence; the release line never says `The next tag has it` from prose, it asks QA to check")
            report = report_text("1", [{"label": "feature: x", "specs": [1]}], [{"label": "feature: x", "result": {**answer, "reason": said}}], "u", "", {}, repo=REPO, rel=rel)
            self.assertNotIn("No action needed.", report)
            self.assertNotIn("The next tag has it", report)
        self.assertEqual(rel.asked, [])
        self.assertEqual(slack_thread.group_entry({"label": "feature: x", "result": answer}, {}, REPO),
                         ("quiet", "• *x* → already handled, The readiness poll timed out. Nothing filed"), "a run on main no longer calls it `a fix is pending in PR #123`")
        for unrelated in ("PR #123 fixed a different failure of this spec.", "PR #123 fixes another error, not this timeout.", "Commit abc1234def fixed the other failure.",
                          "PR #123 fixed the merge conflict; it does not cover this timeout.", "PR #123 fixed it in March, it is not related to this run."):
            self.assertIsNone(slack_thread.handled_ref(unrelated, REPO), unrelated)
        for real in ("PR #123 fixes this timeout. A different failure of the spec is tracked in ENGQA-1.", "The flake is already fixed by PR #123."):
            self.assertEqual(slack_thread.handled_ref(real, REPO), ("pr", "123"), "another sentence that names a different failure does not hide the fix")
        self.assertIsNone(slack_thread.handled_ref("PR #123 fixed this timeout; it is unrelated to the merge conflict.", REPO),
                          "one sentence that calls something unrelated is read as no fix: the line then asks a person, it never says `No action needed` by mistake")
        self.assertEqual(slack_thread.handled_by("Already fixed by PR #9500 on main.", REPO), f"a fix is pending in <https://github.com/{REPO}/pull/9500|PR #9500>")
        self.assertEqual((slack_thread.handled_ref("No fix yet.", REPO), slack_thread.handled_by("No fix yet.", REPO)), (None, ""))

    def test_a_release_run_line_with_a_fix_and_a_question_asks_its_team(self):
        states = {"9200": {"state": "after-run", "backport": 9210, "backport_url": f"https://github.com/{REPO}/pull/9210"}, "9400": {"state": "needs-backport"}}
        answer = {"classification": "flaky", "action_taken": "none", "escalated": True, "owner_team": "ENGCP", "fixed_by": "#9200", "root_cause": "The cache misses the object",
                  "reason": "Rule 1. Question for ENGCP: can the cache miss an object?"}
        line = lambda result: slack_thread.release_line({"label": "feature: auto-nodes", "result": result}, {"ENGCP": "S0CP"}, REPO, FakeLine(states=states))  # noqa: E731
        kind, text = line(answer)
        self.assertEqual(kind, "attention", "a fix that reached the branch does not answer the fixer's question")
        asks = " <!subteam^S0CP> should look: Question for ENGCP: can the cache miss an object? Details on the run page"
        self.assertTrue(text.endswith(" The next tag has it." + asks), text)
        self.assertTrue(line({**answer, "fixed_by": "#9400"})[1].endswith("Needs a backport." + asks), "the question goes with the team it is for, as on main")
        self.assertTrue(line({**answer, "owner_team": ""})[1].endswith(asks), "the team the question names is tagged")
        self.assertEqual(line({**answer, "escalated": False})[0], "quiet")
        self.assertNotIn("should look", line({**answer, "escalated": False})[1])
        groups = [{"label": "feature: auto-nodes", "specs": [1]}]
        report = report_text("1", groups, [{"label": "feature: auto-nodes", "result": answer}], "u", "", {"ENGCP": "S0CP"}, repo=REPO, rel=FakeLine(states=states))
        self.assertNotIn("No action needed.", report)

    def test_a_release_run_never_takes_the_bot_s_older_fix_for_the_fix(self):
        group = {"specs": [{"full_name": "A one", "history": ["failed"] + ["passed"] * 13}]}
        known = {"specs": {"A one": {"flags": {"merged_fix": 9601}}}}
        plain = {"classification": "flaky", "action_taken": "none", "escalated": False, "root_cause": "The readiness poll gives up too early"}
        for state in ("after-run", "needs-backport", "backport-open", "in-run", ""):
            report = report_text("1", [{"label": "feature: db-connector", **group}], [{"label": "feature: db-connector", "result": plain}], "u", "", {}, repo=REPO, known=known,
                                 rel=FakeLine(states={"9601": {"state": state}} if state else {}))
            self.assertIn("\n• *db-connector* → *flaky test*, no fix on main yet\n", report, state)
            self.assertNotIn("No action needed.", report, "a flaky test nobody fixed is not done")
            self.assertNotIn("The next tag has it", report)
            self.assertNotIn("9601", report, "the older fix was matched by the spec's name, not by this failure; the run page has the lookup")
        named = {**plain, "fixed_by": "#9601"}
        self.assertEqual(slack_thread.release_line({"label": "feature: db-connector", "result": named}, {}, REPO, FakeLine(states={"9601": {"state": "needs-backport"}}))[1],
                         f"fixed on main by <https://github.com/{REPO}/pull/9601|PR #9601>, not in `release-5.0`. Needs a backport",
                         "the fixer named it for this failure: that is the evidence")
        on_main = slack_thread.group_entry({"label": "feature: db-connector", "result": named}, {}, REPO, group=group, known=known)[1]
        self.assertTrue(on_main.endswith(" · an earlier fix, PR #9601, was merged"), "a run on main keeps the phrase as it was")

    def test_a_release_run_line_files_nothing_and_says_so(self):
        rel = FakeLine()
        teams = {"ENGCP": "S0CP"}
        base = {"action_taken": "none", "escalated": False, "root_cause": "The node class never shows up"}
        line = lambda result: slack_thread.release_line({"label": "feature: auto-nodes", "result": result}, teams, REPO, rel)  # noqa: E731
        person = "should look. Details on the run page"
        self.assertEqual(line({**base, "classification": "flaky"}), ("attention", "flaky test, no fix on main yet"))
        self.assertEqual(line({**base, "classification": "bug", "escalated": True, "owner_team": "ENGCP"}),
                         ("attention", f"product bug, no issue filed. <!subteam^S0CP> {person}"))
        self.assertEqual(line({**base, "classification": "unclear", "escalated": True, "unsure": "I could not read the cache."}),
                         ("attention", f"could not decide, flaky or bug, no issue filed. A person {person}"))
        self.assertEqual(line({**base, "classification": "flaky", "escalated": True, "reason": "Rule 2. Question for ENGCP: can the cache miss an object?"}),
                         ("attention", "flaky test, no fix on main yet. <!subteam^S0CP> should look: Question for ENGCP: can the cache miss an object? Details on the run page"),
                         "the team the question names is tagged, with the question")
        asking = {**base, "classification": "bug", "escalated": True, "owner_team": "ENGCP", "reason": "Rule 4: the cache drops the node class. Is the <watch> cache meant to miss it?"}
        self.assertEqual(line(asking)[1], "product bug, no issue filed. <!subteam^S0CP> should look: Is the &lt;watch&gt; cache meant to miss it? Details on the run page")
        self.assertEqual(line({**asking, "reason": "Rule 4: the cache drops the node class."})[1], f"product bug, no issue filed. <!subteam^S0CP> {person}",
                         "a reason that asks nothing adds nothing")
        self.assertEqual(line({**asking, "escalated": False})[1], f"product bug, no issue filed. <!subteam^S0CP> {person}", "only an escalated answer asks a question")
        self.assertEqual(line({**base, "classification": "flaky", "reason": "fix rejected: the council objected"}), ("attention", f"flaky test, no fix on main yet. A person {person}"))
        self.assertEqual(line({**base, "classification": "flaky", "guard": "answered `pr` with https://github.com/x/y/pull/1"}),
                         ("attention", "⚠️ the fixer answered `pr` with https://github.com/x/y/pull/1 in a triage-only run. Please check that nothing was opened"))
        tracked = {**base, "classification": "flaky", "ticket_url": "https://linear.app/loft/issue/ENGCP-2119/x"}
        self.assertEqual(line(tracked), ("quiet", "already tracked in <https://linear.app/loft/issue/ENGCP-2119/x|ENGCP-2119>, nothing new filed"))
        self.assertEqual(line({**tracked, "escalated": True}), ("attention", f"already tracked in <https://linear.app/loft/issue/ENGCP-2119/x|ENGCP-2119>. <!subteam^S0CP> {person}"),
                         "the issue's team is tagged")
        self.assertEqual(line({**base, "classification": "infra"}), ("quiet", "infra, nothing filed"))
        self.assertEqual(slack_thread.release_line({"label": "feature: auto-nodes"}, teams, REPO, rel), ("attention", "no answer, the fixer step failed. Details on the run page"))
        self.assertEqual(rel.asked, [], "no fix was named, so nothing was looked up")
        self.assertEqual(slack_thread.run_name("7", RUN, FakeLine(release={"ref": "release-5.0", "branch": "release-5.0"})), f"<{RUN}|nightly run 7> on `release-5.0`",
                         "a run on the branch itself names it once")

    def test_a_release_run_puts_specs_with_the_same_verdict_on_one_line_even_with_a_note(self):
        fix = lambda n: f"<https://github.com/{REPO}/pull/{n}|PR #{n}>"  # noqa: E731
        rel = FakeLine(states={"9551": {"state": "needs-backport"}, "45aaa20a81": {"state": "needs-backport", "pr": 9551, "url": f"https://github.com/{REPO}/pull/9551"},
                               "9382": {"state": "backport-open", "backport": 9543, "backport_url": f"https://github.com/{REPO}/pull/9543"}})
        spec = lambda label, name, fails: {"label": label, "spec": name, "specs": [{"full_name": name, "history": ["failed"] + ["failed"] * fails + ["passed"] * (12 - fails)}]}  # noqa: E731
        groups = [spec("feature: audit-iam", "Audit A", 0), spec("feature: connected-cluster", "Direct endpoint", 1), spec("feature: audit-iam", "Audit B", 0),
                  spec("feature: audit-iam", "Audit C", 2), spec("feature: audit-iam", "Audit D", 0), spec("feature: audit-iam", "Audit E", 0)]
        base = {"classification": "flaky", "action_taken": "none", "escalated": False, "root_cause": "The setup connects without TLS"}
        results = [{**base, "fixed_by": "45aaa20a81"}, {**base, "fixed_by": "#9382", "ticket_url": "https://linear.app/loft/issue/ENGPLAT-1459/x"},
                   {**base, "fixed_by": f"https://github.com/{REPO}/pull/9551"}, {**base, "fixed_by": "#9551"},
                   {**base, "classification": "bug", "escalated": True, "owner_team": "ENGCP", "root_cause": "The audit backend drops events"},
                   {**base, "fixed_by": "#9551", "unsure": "I could not read the RDS logs."}]
        answers = [{"label": g["label"], "spec": g["spec"], "result": r} for g, r in zip(groups, results)]
        text = report_text("43925321013", groups, answers, "https://x/run", "S0QA", {"ENGCP": "S0CP"}, repo=REPO, nightly_url=RUN, rel=rel).split("\n")
        self.assertEqual(text, [
            f"🤖 *Flake fixer report* · `v5.0.0-rc.7` <{RUN}|nightly run 43925321013>, triage only", "6 failed specs in 6 groups", "",
            f"• *audit-iam* (4 specs) → *fixed on main by* {fix(9551)}, not in `release-5.0`. Needs a backport",
            f"• *connected-cluster* → *fixed on main by* {fix(9382)}. Backport {fix(9543)} to `release-5.0` is open, not merged yet",
            "• *audit-iam* → *product bug*, no issue filed. <!subteam^S0CP> should look. Details on the run page", "",
            "<https://x/run|Autopilot run> · cc <!subteam^S0QA>"],
            "a commit and a pull request that are the same fix share a line, a note on the run page does not split it, and a spec that needs a person keeps its own line")
        self.assertRegex(text[0], slack_thread.report_marker("43925321013"), "a run on main still finds this report by its heading")
        quiet = FakeLine(states={"9551": {"state": "after-run"}})
        done = report_text("1", groups[:1], [{**answers[0], "result": {**base, "fixed_by": "#9551"}}], "u", "", {}, repo=REPO, rel=quiet)
        self.assertIn(f"• *audit-iam* → *fixed by* {fix(9551)}, which reached `release-5.0` after this run's commit. The next tag has it\n\nNo action needed.", done)
        rejected = {**answers[0], "result": {**base, "fixed_by": "#9551", "reason": "fix rejected: the council objected"}}
        self.assertIn("\n• *audit-iam* → *flaky test*, no fix on main yet. A person should look. Details on the run page\n",
                      report_text("1", groups[:1], [rejected], "u", "", {}, repo=REPO, rel=quiet), "a rejected fix is no fix, and it needs a person")
        held = FakeLine(states={"9551": {"state": "in-run"}})
        two = [{**answers[0], "result": {**base, "fixed_by": "#9551"}}, {**answers[2], "result": {**base, "fixed_by": "#9551"}}]
        text = report_text("1", [groups[0], groups[2]], two, "u", "", {}, repo=REPO, rel=held)
        self.assertIn(f"• *audit-iam* (2 specs) → {fix(9551)} is already in this run's commit and the spec still failed, so that fix did not hold. A person should look. "
                      "Details on the run page\n", text, "a fix the run's commit already had did not hold")
        self.assertNotIn("No action needed.", text)
        ticket = {**base, "ticket_url": "https://linear.app/loft/issue/ENGCP-2200/x"}
        self.assertTrue(report_text("1", groups[:1], [{**answers[0], "result": ticket}], "u", "", {}, repo=REPO, rel=quiet).endswith(
            "• *audit-iam* → *already tracked in* <https://linear.app/loft/issue/ENGCP-2200/x|ENGCP-2200>, nothing new filed\n\nNo action needed.\n"
            "<u|Autopilot run> · cc @qa-team"), "a spec an open ticket already tracks needs nothing from QA")
        known = {"specs": {"Audit A": {"flags": {"merged_fix": 9400}}, "Audit B": {"flags": {"open_issue": "ENGQA-9"}, "issues": [{"id": "ENGQA-9", "url": ""}]}}}
        lines = report_text("1", [groups[0], groups[2]], two, "u", "", {}, repo=REPO, known=known,
                            rel=FakeLine(states={"9551": {"state": "needs-backport"}, "9400": {"state": "needs-backport"}})).split("\n")
        self.assertEqual(lines[1:6], ["2 failed specs in 2 groups", "", f"• *audit-iam* → *fixed on main by* {fix(9551)}, not in `release-5.0`. Needs a backport",
                                      f"• *audit-iam* → *fixed on main by* {fix(9551)}, not in `release-5.0`. Needs a backport · ENGQA-9 is open", ""],
                         "an open ticket the lookup found stays on the line, so nobody files it again; the bot's older fix is on the run page")
        failed = {"specs": {"Audit A": {"flags": {"linear_failed": True}}, "Audit B": {"flags": {"linear_failed": True}}}}
        lines = report_text("1", [groups[0], groups[2]], two, "u", "", {}, repo=REPO, known=failed, rel=FakeLine(states={"9551": {"state": "needs-backport"}})).split("\n")
        self.assertEqual(lines[3], f"• *audit-iam* (2 specs) → *fixed on main by* {fix(9551)}, not in `release-5.0`. Needs a backport · the ticket lookup failed, check Linear by hand")
        both = {"specs": {"Audit A": {"flags": {"merged_fix": 9400, "linear_failed": True}}}}
        lines = report_text("1", groups[:1], two[:1], "u", "", {}, repo=REPO, known=both, rel=FakeLine(states={"9551": {"state": "needs-backport"}})).split("\n")
        self.assertTrue(lines[3].endswith(" · the ticket lookup failed, check Linear by hand"),
                        "the bot's older fix for the spec, found on GitHub, does not hide that Linear was not searched")
        linked = [{**two[0], "result": {**base, "ticket_url": "https://linear.app/loft/issue/ENGQA-9/x"}}]
        self.assertTrue(report_text("1", [groups[2]], [{**linked[0], "spec": "Audit B", "label": groups[2]["label"]}], "u", "", {}, repo=REPO, known=known, rel=quiet).split("\n")[3]
                        .endswith("|ENGQA-9>, nothing new filed"), "a ticket the line already links is not named twice")

    def test_a_url_the_agent_made_up_is_not_used_and_does_not_lose_the_report(self):
        teams = {}
        foreign = {"label": "feature: kubectl-shell", "result": {"classification": "flaky", "action_taken": "pr", "pr_url": "https://github.com/loft-sh/vcluster-pro/pull/77", "reason": "Rule 2. More."}}
        self.assertEqual(group_line(foreign, teams, REPO), "• *kubectl-shell* → flaky, Rule 2", "another repo's PR was never verified here")
        no_pull = dict(foreign, result=dict(foreign["result"], pr_url="https://github.com/loft-sh/loft-enterprise/issues/42"))
        self.assertEqual(group_line(no_pull, teams, REPO), "• *kubectl-shell* → flaky, Rule 2")
        bad_ticket = {"label": "integration: argocd", "result": {"classification": "bug", "action_taken": "ticket", "ticket_url": "https://evil.example/ENGQA-1", "root_cause": "Restart marks the app"}}
        self.assertEqual(group_line(bad_ticket, teams, REPO), "• *argocd* → bug, Restart marks the app")
        linked_bad = {"label": "node-profiles", "result": {"classification": "unclear", "action_taken": "none", "ticket_url": "https://evil.example/x", "reason": "Rule 3."}}
        self.assertEqual(group_line(linked_bad, teams, REPO), "• *node-profiles* → unclear, Rule 3", "not 'already handled': the link it claims is not an issue")

    def test_the_plain_line_the_truncation_and_a_github_issue_as_ticket(self):
        no_url = {"label": "feature: x", "result": {"classification": "flaky", "action_taken": "pr", "pr_url": None, "reason": "Rule 2, the PR call failed."}}
        self.assertEqual(group_line(no_url, {}, REPO), "• *x* → flaky, Rule 2, the PR call failed")
        long = {"label": "feature: x", "result": {"classification": "infra", "action_taken": "none", "root_cause": "a" * 200}}
        self.assertEqual(group_line(long, {}, REPO), "• *x* → infra, " + "a" * 160 + "… Nothing filed")
        gh_issue = {"label": "feature: x", "result": {"classification": "bug", "action_taken": "ticket", "ticket_url": "https://github.com/loft-sh/loft-enterprise/issues/9", "root_cause": "boom"}}
        self.assertEqual(group_line(gh_issue, {}, REPO), "• *x* → bug, boom", "a GitHub issue is not a Linear ticket the fixer may file")

    def test_a_long_cause_is_cut_at_a_clause_break_and_an_existing_fix_is_linked(self):
        cause = ("Azure answers SkuNotAvailable for Standard_B1ms PostgreSQL flexible servers in the three regions closest to the runner "
                 "even though their capabilities API lists the SKU, and the test fixture gives up after those three regions.")
        reason = "Rule 1 (already handled) on top of an infra cause. Open draft PR #9516 (janroehrich/flakes-10) fixes this cause: it changes db_connector.go."
        infra = {"label": "feature: db-connector", "result": {"classification": "infra", "action_taken": "none", "root_cause": cause, "reason": reason}}
        self.assertEqual(group_line(infra, {}, REPO), "• *db-connector* → infra, Azure answers SkuNotAvailable for Standard_B1ms PostgreSQL flexible servers in the three regions closest to the runner… "
                         f"A fix is pending in <https://github.com/{REPO}/pull/9516|PR #9516>, nothing filed", "an open PR is pending, not merged")
        cause_first = {"label": "feature: x", "result": {"classification": "flaky", "action_taken": "none", "root_cause": "The wait is too short",
                                                           "reason": "The flake was introduced by commit 1a2b3c4d5e in the helper; PR #9400 already restores it."}}
        self.assertEqual(group_line(cause_first, {}, REPO), f"• *x* → a fix is pending in <https://github.com/{REPO}/pull/9400|PR #9400>, The wait is too short. Nothing filed",
                         "the reference next to the fixing verb, never the cause")
        self.assertEqual(group_line(dict(cause_first, result=dict(cause_first["result"], reason="The flake was introduced by commit 1a2b3c4d5e in the helper.")), {}, REPO),
                         "• *x* → already handled, The wait is too short. Nothing filed", "a cause alone links nothing")
        pending = f"• *x* → a fix is pending in <https://github.com/{REPO}/pull/9400|PR #9400>, The wait is too short. Nothing filed"
        for reason in ("The flake was introduced by commit 1a2b3c4d5e in the helper, and PR #9400 already restores it.",
                       "Commit 1a2b3c4d5e broke the wait but PR #9400 fixes it.",
                       "PR #9400 fixes what commit 1a2b3c4d5e broke.",
                       "What commit 1a2b3c4d5e broke is fixed by PR #9400.",
                       "The regression in commit 1a2b3c4d5e already has an open fix in PR #9400.",
                       "commit 1a2b3c4d5e already has an open fix in PR #9400.",
                       "Rule 1 applies: a fix is pending in PR #9400 for the regression commit 1a2b3c4d5e caused."):
            self.assertEqual(group_line(dict(cause_first, result=dict(cause_first["result"], reason=reason)), {}, REPO), pending, reason)
        for reason in ("The regression since commit 1a2b3c4d5e is tracked, PR #9400 is unrelated.", "Rule 1: commit 1a2b3c4d5e on main changed the helper.",
                       "This flake is not fixed by PR #9400, which only touches the helper.", "It hasn't been fixed in PR #9400 yet."):
            self.assertEqual(group_line(dict(cause_first, result=dict(cause_first["result"], reason=reason)), {}, REPO), "• *x* → already handled, The wait is too short. Nothing filed",
                             f"no fixing phrase points at a reference: {reason}")
        handled = {"label": "feature: x", "result": {"classification": "flaky", "action_taken": "none", "root_cause": "The wait is too short", "reason": "Rule 1: commit 0123abcd4567 on main already fixes the wait."}}
        field = dict(cause_first, result=dict(cause_first["result"], fixed_by=f"https://github.com/{REPO}/pull/9400", reason="Rule 1, commit 1a2b3c4d5e fixes it."))
        self.assertEqual(group_line(field, {}, REPO), f"• *x* → a fix is pending in <https://github.com/{REPO}/pull/9400|PR #9400>, The wait is too short. Nothing filed",
                         "the fixer's own field wins over its prose")
        for ref in ("PR #9400", "#9400", "9400", f"https://github.com/{REPO}/pull/9400/files"):
            self.assertEqual(group_line(dict(field, result=dict(field["result"], fixed_by=ref)), {}, REPO),
                             f"• *x* → a fix is pending in <https://github.com/{REPO}/pull/9400|PR #9400>, The wait is too short. Nothing filed", f"a looser reference still counts: {ref}")
        for sha in ("0123abcd4567", f"https://github.com/{REPO}/commit/0123abcd4567"):
            self.assertEqual(group_line(dict(field, result=dict(field["result"], fixed_by=sha)), {}, REPO),
                             f"• *x* → already fixed by <https://github.com/{REPO}/commit/0123abcd4567|commit 0123abcd45>, The wait is too short. Nothing filed")
        foreign = dict(field, result=dict(field["result"], fixed_by="https://github.com/loft-sh/vcluster-pro/pull/9400"))
        self.assertEqual(group_line(foreign, {}, REPO), f"• *x* → already fixed by <https://github.com/{REPO}/commit/1a2b3c4d5e|commit 1a2b3c4d5e>, The wait is too short. Nothing filed",
                         "another repo's reference is not used; the reason still is")
        self.assertEqual(group_line(handled, {}, REPO), f"• *x* → already fixed by <https://github.com/{REPO}/commit/0123abcd4567|commit 0123abcd45>, The wait is too short. Nothing filed")
        self.assertEqual([slack_thread.fixed_ref(a["result"], REPO) for a in (field, dict(field, result=dict(field["result"], fixed_by="0123abcd4567")), foreign, handled)],
                         [("pr", "9400"), ("commit", "0123abcd4567"), None, None], "only the fixer's own field is a reference, its prose and another repo's link are not")
        rejected = {"label": "feature: x", "result": {"classification": "flaky", "action_taken": "none", "root_cause": "The wait is too short", "reason": "fix rejected: the council failed masking twice."}}
        self.assertEqual(group_line(rejected, {}, REPO), "• *x* → flaky, no fix written, The wait is too short. Needs a person, see the run")
        rejected_pr = dict(rejected, result=dict(rejected["result"], reason="fix rejected: PR #9400 fixes the same helper, the council objected."))
        self.assertEqual(group_line(rejected_pr, {}, REPO), "• *x* → flaky, no fix written, The wait is too short. Needs a person, see the run", "a rejected fix is never 'fixed by'")
        self.assertEqual(group_line(dict(handled, result=dict(handled["result"], reason="Rule 1, a commit on main fixed it.")), {}, REPO), "• *x* → already handled, The wait is too short. Nothing filed",
                         "nothing to link: the old line")
        self.assertEqual(short_fact("a, b. c"), "a, b")
        self.assertEqual(short_fact("Ironic could not reach the image mirror.\nThe download timed out."), "Ironic could not reach the image mirror", "a newline ends the sentence too")
        self.assertEqual(short_fact("line one\nline two"), "line one")
        self.assertEqual(group_line({"label": "feature: x", "result": {"classification": "infra", "action_taken": "none", "reason": ""}}, {}, REPO), "• *x* → infra, no reason given. Nothing filed")
        self.assertEqual(short_fact("w" * 100 + " " + "x" * 100), "w" * 100 + "…", "no clause break: the last space")
        self.assertEqual(short_fact("w" * 50 + ", " + "x" * 50 + " and " + "y" * 70), "w" * 50 + ", " + "x" * 50 + "…", "the last clause break that fits")
        self.assertEqual(short_fact("w" * 50 + ", " + "x" * 120), "w" * 50 + "…", "a break in the first half is not used when there is nothing better")
        self.assertEqual(short_fact("w" * 50 + ", " + "x" * 50 + " " + "y" * 70), "w" * 50 + ", " + "x" * 50 + "…", "a later space beats an early clause break")

    def test_a_report_with_nothing_to_do_says_so(self):
        groups = [{"label": "a", "specs": [1]}, {"label": "b", "specs": [1]}]
        quiet = [{"label": "a", "result": {"classification": "infra", "action_taken": "none", "reason": "x"}},
                 {"label": "b", "result": {"classification": "unclear", "action_taken": "none", "ticket_url": "https://linear.app/loft/issue/ENGQA-2098/x", "reason": "Rule 3."}}]
        text = report_text("1", groups, quiet, "https://x/run", "", {}, [{"label": "c", "specs": [1], "skipped": "open PR #42"}], repo=REPO)
        self.assertTrue(text.endswith("\n\nNo action needed.\n<https://x/run|Autopilot run> · cc @qa-team"), text)
        self.assertNotIn("No action needed", report_text("1", groups, quiet, "u", "", {}, [{"label": "c", "specs": [1], "skipped": "cap reached"}], repo=REPO), "a spec nobody looked at")
        self.assertNotIn("No action needed", report_text("1", groups, [quiet[0], {"label": "b", "result": None}], "u", "", {}, repo=REPO), "a failed fixer step")
        self.assertNotIn("No action needed", report_text("1", groups, [quiet[0], dict(quiet[1], result=dict(quiet[1]["result"], escalated=True))], "u", "", {}, repo=REPO), "a closed issue back")
        self.assertNotIn("No action needed", report_text("1", [], [], "u", "", {}, repo=REPO), "nothing reported")
        escalated = {"label": "a", "result": {"classification": "unclear", "action_taken": "none", "escalated": True, "reason": "x", "root_cause": "x"}}
        text = report_text("1", groups, [escalated, quiet[1]], "u", "", {}, repo=REPO)
        self.assertIn("• *a* → *unclear*, no fix written, x. Needs a person, see the run", text)
        self.assertNotIn("No action needed", text, "an escalated answer without a ticket needs a person")
        self.assertNotIn("No action needed", report_text("1", groups, [dict(quiet[0], result=dict(quiet[0]["result"], escalated=True)), quiet[1]], "u", "", {}, repo=REPO), "an escalated infra answer too")
        ticket = dict(quiet[0], result={"classification": "bug", "action_taken": "ticket", "ticket_url": "https://linear.app/loft/issue/ENGQA-1/x", "root_cause": "nothing filed"})
        self.assertNotIn("No action needed", report_text("1", groups, [ticket, quiet[1]], "u", "", {}, repo=REPO), "a line is judged by what it means, not by how it ends")

    def test_a_pr_whose_verification_already_spoke_in_the_thread_is_not_promised_again(self):
        pr = {"label": "feature: kubectl-shell", "result": {"classification": "flaky", "action_taken": "pr", "pr_url": PR_URL, "reason": "Rule 2."}}
        self.assertEqual(group_line(pr, {}, REPO, {"42": "verified"}), f"• *kubectl-shell* → fix written, <{PR_URL}|PR #42> is verified, see above")
        self.assertEqual(group_line(pr, {}, REPO, {"42": "needs-person"}), f"• *kubectl-shell* → fix written, <{PR_URL}|PR #42> needs a person, see above")
        self.assertIn("is being verified", group_line(pr, {}, REPO, {"421": "verified"}), "another PR's state is not this one's")
        self.assertEqual(pr_states([reply(f"x: PR #42 needs a person: boom. {PR_URL}", "1.0"), reply("y: PR #7 is verified (3 feature runs green, PR checks green) and ready for review: u", "1.1"),
                                    reply("no PR here", "1.2"), reply(handover_text("x", PR_URL + "1", 3, ""), "1.3"), reply(needs_person_text("x", PR_URL + "2", ["boom"], ""), "1.4"),
                                    {"type": "message", "user": "U0PIOTR", "ts": "1.5", "text": f"Why does <{PR_URL}3|PR #423> needs a person again? PR #424 is verified by whom?"},
                                    reply(f"Flake fixer report for nightly run {RUN}\n• *x* → fix written, <{PR_URL}5|PR #425> needs a person, see above", "1.6")]),
                         {"42": "needs-person", "7": "verified", "421": "verified", "422": "needs-person"},
                         "the bot's own headers count, the replies before this change included; a person's question and a report's lines do not")
        self.assertNotIn("ready for review", group_line(pr, {}, REPO, {"42": "verified"}), "the hand-over that could not flip the PR also says 'is verified ... but still a draft'")
        self.assertNotIn("draft", group_line(pr, {}, REPO, {"42": "needs-person"}), "a skipped verification can mean the PR is already out of draft")

    def test_specs_an_open_pr_already_covers_count_in_the_header(self):
        groups = [{"label": "a", "specs": [1], "covered": [{"full_name": "x", "pr": 9}, {"full_name": "y", "pr": 9}]}]
        text = report_text("1", groups, [{"label": "a", "result": None}], "u", "", {}, repo=REPO)
        self.assertEqual(text.splitlines()[:2], ["🤖 *Flake fixer report* · nightly run 1", "3 failed specs in 1 group"])

    def test_what_the_fixer_is_not_sure_about_is_said_in_its_words_and_is_never_quiet(self):
        sure = {"classification": "infra", "action_taken": "none", "root_cause": "Ironic could not reach the image mirror", "confidence": "verified", "reason": "Rule 6."}
        said = "The log ends before the download error, so the mirror outage is a guess.\nThe mirror's status for 02:10 UTC would settle it."
        line = "• *metal3* → infra, Ironic could not reach the image mirror. Nothing filed"

        def entry(**fields):
            return slack_thread.group_entry({"label": "node-provider: metal3", "result": dict(sure, **fields)}, {}, REPO)
        self.assertEqual(entry(), ("quiet", line))
        self.assertEqual(entry(confidence="guess", unsure=said), ("attention", line + ". Not sure: The log ends before the download error, so the mirror outage is a guess. "
                                                                                      "The mirror's status for 02:10 UTC would settle it."))
        self.assertEqual(entry(unsure="The second opinion did not answer"), ("attention", line + ". Not sure: The second opinion did not answer."), "a doubt counts whatever the confidence says")
        self.assertEqual(entry(confidence="guess", reason="Decided on the excerpt alone. The reruns were unavailable."),
                         ("attention", line + ". Not sure: Decided on the excerpt alone. The reruns were unavailable."), "a guess without its own words says its reason")
        self.assertEqual(entry(confidence="guess", unsure="First doubt. " + "word " * 80 + "end.")[1], line + ". Not sure: First doubt.", "whole sentences, 300 characters at most")
        self.assertEqual(entry(unsure="<!channel> & co")[1], line + ". Not sure: &lt;!channel&gt; &amp; co.")
        self.assertEqual(entry(unsure=["not", "text"]), ("quiet", line), "only text is a doubt")
        pr = {"label": "feature: kubectl-shell", "result": {"classification": "flaky", "action_taken": "pr", "pr_url": PR_URL, "confidence": "guess", "unsure": "The race is a guess."}}
        self.assertEqual(slack_thread.group_entry(pr, {}, REPO), ("pending", f"• *kubectl-shell* → fix written, <{PR_URL}|PR #42> is being verified. Not sure: The race is a guess."),
                         "a PR is still followed up")
        groups = [{"label": "node-provider: metal3", "specs": [1]}]
        self.assertIn("No action needed.", report_text("1", groups, [{"label": "node-provider: metal3", "result": sure}], "u", "", {}, repo=REPO))
        self.assertNotIn("No action needed.", report_text("1", groups, [{"label": "node-provider: metal3", "result": dict(sure, unsure=said)}], "u", "", {}, repo=REPO),
                         "a doubt is something for a person to read")

    def test_whole_sentences_keeps_what_fits_and_never_stops_mid_sentence(self):
        cut = slack_thread.whole_sentences
        self.assertEqual(cut("One. Two.\nThree", 300), "One. Two. Three.")
        self.assertEqual(cut("First one. Second one. " + "word " * 80 + "end.", 60), "First one. Second one.", "both sentences that fit stay, the long tail goes")
        long = cut("word " * 80, 60)
        self.assertTrue(long.endswith("…") and len(long) <= 61 and not long.endswith(" …"), "one sentence over the limit is cut at a word, with the mark that it was cut")
        self.assertEqual((cut("", 60), cut(None, 60), cut(["x"], 60)), ("", "", ""))
        self.assertEqual(cut("Is it the cluster? It is! " + "word " * 80 + "end.", 60), "Is it the cluster? It is!", "a question or an exclamation ends a sentence too")
        self.assertEqual(slack_thread.said({"reason": "Rule 3."}), "Rule 3.", "without a doubt the fixer's reason speaks")
        self.assertEqual(slack_thread.said({"reason": "Rule 3.", "unsure": "Not the logs."}), "Not the logs.")

    def test_only_a_reply_s_first_line_says_what_became_of_a_pr(self):
        quoted = {"bot_id": "B1", "text": "🤖 *Flake fixer report* · nightly run 1\n\n• *x* → infra. Not sure: PR #42 needs a person to check the logs, and PR #7 is verified by hand."}
        self.assertEqual(pr_states([quoted]), {}, "the fixer's words in a report line are not a follow-up")
        self.assertEqual(pr_states([quoted, {"bot_id": "B1", "text": f"🙋 *x* · <{PR_URL}|PR #42> needs a person\n\n• The fixer says: PR #42 is verified in my view"}]), {"42": "needs-person"})
        self.assertTrue(slack_thread.already_replied("t", "c", "5.0", slack_thread.needs_person_marker("42"), messages=[quoted]), "the report and stop checks still read the whole message")
        self.assertFalse(slack_thread.already_replied("t", "c", "5.0", slack_thread.needs_person_marker("42"), messages=[quoted], headers=True))

    def test_agent_and_log_text_is_escaped_for_slack(self):
        gomega = {"label": "feature: x", "result": {"classification": "infra", "action_taken": "none", "root_cause": "Expected <int>: 1 to equal <int>: 2 & <!here> said the log"}}
        self.assertEqual(group_line(gomega, {}, REPO), "• *x* → infra, Expected &lt;int&gt;: 1 to equal &lt;int&gt;: 2 &amp; &lt;!here&gt; said the log. Nothing filed")
        self.assertIn("\n• the log said &lt;!channel&gt; &amp; more\n", needs_person_text("x", PR_URL, "the log said <!channel> & more.", ""))
        self.assertIn("suite-level failure (&lt;nil&gt; pointer)", stop_phrase("suite-failure: <nil> pointer") if False else slack_thread.stopped_text("1", stop_phrase("suite-failure: <nil> pointer"), "u"))
        self.assertEqual(label_of("feature: <x>"), "&lt;x&gt;")

    def test_the_report_counts_specs_and_groups_and_tags_qa_once_at_the_end(self):
        groups = [{"label": "a", "specs": [1, 2]}, {"label": "b", "specs": [1]}]
        skipped = [{"label": "c", "specs": [1], "skipped": "cap reached"}]
        answers = [{"label": "a", "result": {"classification": "infra", "action_taken": "none", "reason": "x"}}, {"label": "b", "result": None}]
        text = report_text("42538087111", groups, answers, "https://x/run", "S0QATEAM", {}, skipped, repo=REPO, nightly_url=RUN)
        lines = text.split("\n")
        self.assertEqual(lines[:2], [f"🤖 *Flake fixer report* · <{RUN}|nightly run 42538087111>", "4 failed specs in 3 groups"])
        self.assertEqual(lines[3:6], ["• *a* → *infra*, x. Nothing filed", "• *b* → *no answer*, the fixer step failed, see the run", "• *c* → *skipped*, cap reached"])
        self.assertEqual(lines[-1], f"<https://x/run|Autopilot run> · cc {QA}")
        self.assertEqual(text.count("subteam"), 1)
        self.assertNotIn("I reply here", text, "no PR in this report: nothing to promise")
        pr = [{"label": "feature: k", "result": {"classification": "flaky", "action_taken": "pr", "pr_url": PR_URL, "reason": "Rule 2."}}]
        self.assertIn("\n\nI reply here when a PR is ready for review or needs a person.\n<https://x/run|Autopilot run> · cc @qa-team", report_text("1", [{"label": "feature: k", "specs": [1]}], pr, "https://x/run", "", {}, repo=REPO))


class MainTest(unittest.TestCase):
    def test_the_hand_over_reply_lands_in_the_alert_s_thread_with_the_group_the_proof_and_the_qa_tag(self):
        send = FakeSlack([page([alert("1794200000.000100", RUN)])])
        with tempfile.TemporaryDirectory() as tmp:
            verify = os.path.join(tmp, "verify.json")
            with open(verify, "w") as f:
                json.dump({"runs": [{"n": 1}, {"n": 2}, {"n": 3}], "review_requested": "team `eng-qa`"}, f)
            code, result, summary = run_main(send, {"SLACK_BOT_TOKEN": TOKEN, "SLACK_QA_GROUP": "S0QATEAM"}, tmp,
                                             extra=("--label", "feature: containsAny kubectl-shell", "--verify", verify))
        self.assertEqual(code, 0)
        (history,) = send.history()
        self.assertEqual(history[1]["oldest"], "1794182585.000000")
        (post,) = send.posts()
        self.assertEqual(post[1], {"channel": "C08JT9DPFNF", "thread_ts": "1794200000.000100",
                                   "text": f"✅ *kubectl-shell* · <{PR_URL}|PR #42> is ready for review\n\n• 3 feature runs green\n• PR checks green\n• Review requested from team `eng-qa`\n\n{QA}"})
        self.assertEqual(post[2]["Authorization"], f"Bearer {TOKEN}")
        self.assertEqual(result, {"posted": True, "channel": "C08JT9DPFNF", "mode": "handover", "thread_ts": "1794200000.000100", "ts": "1794200001.000200"})
        self.assertIn("replied in thread 1794200000.000100", summary)
        self.assertNotIn(TOKEN, summary)

    def test_a_run_that_failed_outside_the_fix_in_both_attempts_is_named_in_the_hand_over_reply(self):
        send = FakeSlack([page([alert("5.0", RUN)])])
        with tempfile.TemporaryDirectory() as tmp:
            verify = os.path.join(tmp, "verify.json")
            with open(verify, "w") as f:
                json.dump({"runs": [{"n": 1}, {"n": 2}, {"n": 3}], "unrelated": [{"n": 3, "specs": ["Fleet Grafana bounds"]}]}, f)
            code, result, _ = run_main(send, {"SLACK_BOT_TOKEN": TOKEN}, tmp, extra=("--label", "argocd", "--verify", verify))
        self.assertEqual((code, result["posted"]), (0, True))
        (post,) = send.posts()
        self.assertIn("• ⚠️ Run 3 failed on a spec outside this fix: `Fleet Grafana bounds`, the fixed spec passed in every run\n", post[1]["text"])

    def test_a_reply_in_the_new_shape_is_not_posted_twice(self):
        cases = ((handover_text("x", PR_URL, 3, "S0QATEAM"), ()), (handover_text("x", PR_URL, 3, "", marked_ready=False), ()),
                 (needs_person_text("x", PR_URL, ["boom"], ""), ("--mode", "needs-person")))
        for text, extra in cases:
            send = FakeSlack([page([alert("5.0", RUN)])], replies=[{"ts": "6.0", "text": text}])
            with tempfile.TemporaryDirectory() as tmp:
                _, result, _ = run_main(send, {"SLACK_BOT_TOKEN": TOKEN}, tmp, extra=extra)
            self.assertEqual((result["posted"], send.posts()), (False, []), text.splitlines()[0])
        other = handover_text("x", PR_URL + "1", 3, "")
        send = FakeSlack([page([alert("5.0", RUN)])], replies=[{"ts": "6.0", "text": other}])
        with tempfile.TemporaryDirectory() as tmp:
            _, result, _ = run_main(send, {"SLACK_BOT_TOKEN": TOKEN}, tmp)
        self.assertTrue(result["posted"], "PR #421's reply is not PR #42's")

    def test_a_check_that_went_red_after_the_flip_is_named_instead_of_pr_checks_green(self):
        send = FakeSlack([page([alert("5.0", RUN)])])
        with tempfile.TemporaryDirectory() as tmp:
            verify = os.path.join(tmp, "verify.json")
            with open(verify, "w") as f:
                json.dump({"runs": [{"n": 1}, {"n": 2}, {"n": 3}], "checks_after_ready": {"red": [{"name": "Cursor Bugbot", "url": "https://x/9"}], "pending": []}}, f)
            code, result, _ = run_main(send, {"SLACK_BOT_TOKEN": TOKEN, "SLACK_QA_GROUP": "S0QATEAM"}, tmp, extra=("--label", "kubectl-shell", "--verify", verify))
        self.assertEqual((code, result["posted"]), (0, True))
        (post,) = send.posts()
        self.assertEqual(post[1]["text"], f"✅ *kubectl-shell* · <{PR_URL}|PR #42> is ready for review\n\n• 3 feature runs green\n• ⚠️ Cursor Bugbot did not end green after the ready flip, please look\n\n{QA}")

    def test_a_pr_the_bot_could_not_mark_ready_is_not_called_ready_in_the_thread(self):
        send = FakeSlack([page([alert("5.0", RUN)])])
        with tempfile.TemporaryDirectory() as tmp:
            verify = os.path.join(tmp, "verify.json")
            with open(verify, "w") as f:
                json.dump({"runs": [{"n": 1}, {"n": 2}, {"n": 3}], "marked_ready": False, "checks_after_ready": {"red": [], "pending": []}}, f)
            code, result, _ = run_main(send, {"SLACK_BOT_TOKEN": TOKEN, "SLACK_QA_GROUP": "S0QATEAM"}, tmp, extra=("--label", "kubectl-shell", "--verify", verify))
        self.assertEqual((code, result["posted"]), (0, True))
        (post,) = send.posts()
        self.assertEqual(post[1]["text"], f"🙋 *kubectl-shell* · <{PR_URL}|PR #42> is verified but still a draft\n\n• 3 feature runs green\n• PR checks green\n• The bot could not mark it ready, a person has to\n\n{QA}")

    def test_without_a_group_the_qa_team_is_addressed_in_words_and_the_channel_variable_wins(self):
        send = FakeSlack([page([alert("5.0", RUN)])])
        with tempfile.TemporaryDirectory() as tmp:
            code, result, _ = run_main(send, {"SLACK_BOT_TOKEN": TOKEN, "SLACK_CHANNEL": "C0OTHER"}, tmp)
        self.assertEqual(code, 0)
        (post,) = send.posts()
        self.assertEqual(post[1]["channel"], "C0OTHER")
        self.assertEqual(post[1]["text"], f"✅ *the group* · <{PR_URL}|PR #42> is ready for review\n\n• Feature runs green\n• PR checks green\n\n@qa-team")
        self.assertEqual(result["channel"], "C0OTHER")

    def test_the_needs_a_person_reply_carries_the_reason_from_the_verification(self):
        send = FakeSlack([page([alert("5.0", RUN)])])
        with tempfile.TemporaryDirectory() as tmp:
            verify = os.path.join(tmp, "verify.json")
            with open(verify, "w") as f:
                json.dump({"person_reason": "no revision after round 1, its reason: not my fix"}, f)
            code, result, _ = run_main(send, {"SLACK_BOT_TOKEN": TOKEN, "SLACK_QA_GROUP": "S0QATEAM"}, tmp,
                                       extra=("--mode", "needs-person", "--label", "node-profiles", "--verify", verify))
        self.assertEqual((code, result["posted"], result["mode"]), (0, True, "needs-person"))
        (post,) = send.posts()
        self.assertEqual(post[1]["text"], f"🙋 *node-profiles* · <{PR_URL}|PR #42> needs a person\n\n• no revision after round 1, its reason: not my fix\n\nDetails in the <{PR_URL}|PR comment>.\n{QA}")
        send = FakeSlack([page([alert("5.0", RUN)])])
        with tempfile.TemporaryDirectory() as tmp:
            verify = os.path.join(tmp, "verify.json")
            with open(verify, "w") as f:
                json.dump({"person_why": ["A spec this PR does not touch failed in run 3: `Fleet`", "The fixed spec passed in all 3 runs"],
                           "person_next": "re-run the verification, or mark it ready if the failure is not in this fix", "comment_url": PR_URL + "#issuecomment-5"}, f)
            code, result, _ = run_main(send, {"SLACK_BOT_TOKEN": TOKEN, "SLACK_QA_GROUP": "S0QATEAM"}, tmp, extra=("--mode", "needs-person", "--label", "node-profiles", "--verify", verify))
        (post,) = send.posts()
        self.assertEqual(post[1]["text"], f"🙋 *node-profiles* · <{PR_URL}|PR #42> needs a person\n\n• A spec this PR does not touch failed in run 3: `Fleet`\n• The fixed spec passed in all 3 runs\n\n"
                                          f"Next: re-run the verification, or mark it ready if the failure is not in this fix. Details in the <{PR_URL}#issuecomment-5|PR comment>.\n{QA}")
        send = FakeSlack([page([alert("5.0", RUN)])], replies=[{"ts": "6.0", "text": f"node-profiles: PR #42 needs a person: x. {PR_URL}"}])
        with tempfile.TemporaryDirectory() as tmp:
            _, result, _ = run_main(send, {"SLACK_BOT_TOKEN": TOKEN}, tmp, extra=("--mode", "needs-person"))
        self.assertEqual((result["posted"], send.posts()), (False, []))

    def test_without_a_token_nothing_is_read_or_posted_and_the_record_says_so(self):
        send = FakeSlack([])
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(slack_thread, "gh_api", lambda path: self.fail(f"read {path}")):
                code = main(["--repo", REPO, "--pr", "42", "--out", os.path.join(tmp, "o.json"), "--summary", os.path.join(tmp, "s.md")],
                            send=send, env={})
                with open(os.path.join(tmp, "o.json")) as f:
                    result = json.load(f)
        self.assertEqual(code, 0)
        self.assertEqual(send.calls, [])
        self.assertEqual(result, {"posted": False, "channel": "C08JT9DPFNF", "mode": "handover", "reason": "no Slack bot token, nothing posted"})

    def test_no_alert_in_the_window_posts_nothing_and_exits_zero(self):
        send = FakeSlack([page([alert("3.0", RUN + "0")])])
        with tempfile.TemporaryDirectory() as tmp:
            code, result, summary = run_main(send, {"SLACK_BOT_TOKEN": TOKEN}, tmp)
        self.assertEqual(code, 0)
        self.assertEqual(send.posts(), [])
        self.assertEqual(result["reason"], "no alert for nightly run 42538087111 in the channel, nothing posted")
        self.assertIn("Slack: no alert for nightly run 42538087111", summary)

    def test_a_thread_that_already_links_the_pr_gets_no_second_reply(self):
        send = FakeSlack([page([alert("5.0", RUN)])], replies=[{"ts": "6.0", "text": f"x: PR #42 is verified and ready for review: {PR_URL}"}])
        with tempfile.TemporaryDirectory() as tmp:
            code, result, summary = run_main(send, {"SLACK_BOT_TOKEN": TOKEN}, tmp)
        self.assertEqual(code, 0)
        self.assertEqual(send.posts(), [])
        (replies,) = [c for c in send.calls if c[0] == "conversations.replies"]
        self.assertEqual(replies[1], {"channel": "C08JT9DPFNF", "ts": "5.0", "limit": "200", "include_all_metadata": "true"})
        self.assertEqual(result, {"posted": False, "channel": "C08JT9DPFNF", "mode": "handover", "thread_ts": "5.0",
                                  "reason": "the thread already carries PR #42 is verified, nothing posted"})
        self.assertIn("already carries", summary)

    def test_the_fixer_s_words_in_the_report_do_not_pass_for_a_follow_up(self):
        report = f"🤖 *Flake fixer report* · nightly run 1\n\n• *x* → fix written, <{PR_URL}|PR #42> is being verified. Not sure: PR #42 needs a person to check the logs."
        send = FakeSlack([page([alert("5.0", RUN)])], replies=[{"ts": "6.0", "text": report}])
        with tempfile.TemporaryDirectory() as tmp:
            code, result, _ = run_main(send, {"SLACK_BOT_TOKEN": TOKEN}, tmp, extra=("--mode", "needs-person"))
        self.assertEqual((code, result["posted"], len(send.posts())), (0, True, 1), "the real needs-a-person reply still goes out")

    def test_an_earlier_needs_a_person_reply_does_not_stop_the_hand_over_of_the_mended_pr(self):
        send = FakeSlack([page([alert("5.0", RUN)])], replies=[{"ts": "6.0", "text": f"x: PR #42 needs a person: boom. {PR_URL}  <!subteam^S0QATEAM>"}])
        with tempfile.TemporaryDirectory() as tmp:
            code, result, _ = run_main(send, {"SLACK_BOT_TOKEN": TOKEN}, tmp)
        self.assertEqual((code, result["posted"], len(send.posts())), (0, True, 1), "a person fixed the PR and ran the verification again")

    def test_another_bot_pr_in_the_thread_does_not_stop_this_reply(self):
        other = PR_URL + "1"
        send = FakeSlack([page([alert("5.0", RUN)])], replies=[{"ts": "6.0", "text": f"y: PR #421 is verified: <{other}>"}])
        with tempfile.TemporaryDirectory() as tmp:
            code, result, _ = run_main(send, {"SLACK_BOT_TOKEN": TOKEN}, tmp)
        self.assertEqual(code, 0)
        self.assertTrue(result["posted"])
        self.assertEqual(len(send.posts()), 1)

    def test_a_body_without_a_nightly_run_posts_nothing(self):
        send = FakeSlack([])
        body_less = dict(PR, body="hand-made PR")
        with mock.patch.object(slack_thread, "gh_api", lambda path: body_less), tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "o.json")
            code = main(["--repo", REPO, "--pr", "42", "--out", out], send=send, env={"SLACK_BOT_TOKEN": TOKEN})
            with open(out) as f:
                result = json.load(f)
        self.assertEqual(code, 0)
        self.assertEqual(send.calls, [])
        self.assertEqual(result["reason"], "the PR body names no nightly run, nothing posted")

    def test_the_pr_and_the_groups_file_are_required_for_their_modes(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(slack_thread, "gh_api", api):
            with self.assertRaises(RuntimeError):
                main(["--mode", "needs-person", "--repo", REPO, "--out", os.path.join(tmp, "o.json")], send=FakeSlack([]), env={"SLACK_BOT_TOKEN": TOKEN})
            with self.assertRaises(RuntimeError):
                main(["--mode", "report", "--repo", REPO, "--groups", os.path.join(tmp, "missing.json"), "--out", os.path.join(tmp, "o.json")], send=FakeSlack([]), env={"SLACK_BOT_TOKEN": TOKEN})

    def test_a_failed_post_raises_so_the_step_shows_the_error(self):
        send = FakeSlack([page([alert("5.0", RUN)])], post={"ok": False, "error": "channel_not_found"})
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(slack_thread, "gh_api", api):
            with self.assertRaises(RuntimeError) as cm:
                main(["--repo", REPO, "--pr", "42", "--out", os.path.join(tmp, "o.json")], send=send, env={"SLACK_BOT_TOKEN": TOKEN})
        self.assertIn("chat.postMessage failed: channel_not_found", str(cm.exception))


RELEASE = {"ref": "v5.0.0-rc.7", "branch": "release-5.0", "forked_at": "2026-11-03T20:55:01Z"}
AUTOPILOT_RUN = "https://github.com/loft-sh/loft-enterprise/actions/runs/46538494498"
NEXT_RUN = "https://github.com/loft-sh/loft-enterprise/actions/runs/46999000001"
SLACK_START = re.compile(r"https://github\.com/loft-sh/loft-enterprise/actions/runs/([1-9][0-9]*)(?![0-9A-Za-z_])")


class FakeLine:
    """A release line that answers each fix with the state the test gives it."""

    def __init__(self, repo=REPO, release=RELEASE, head_sha="ef76", states=None):
        self.ref, self.branch, self.head_sha, self.states, self.asked = release["ref"], release["branch"], head_sha, states or {}, []

    def fix_state(self, ref):
        self.asked.append(ref)
        if ref[1] not in self.states:
            return {"state": "unknown"}
        return {**({"pr": int(ref[1]), "url": f"https://github.com/{REPO}/pull/{ref[1]}"} if ref[0] == "pr" else {}), **self.states[ref[1]]}


def write_run(tmp, groups, answers, stop_reason="", release=None):
    """A select artifact plus one agent artifact per answered group, laid out the way the report job downloads them."""
    arts = os.path.join(tmp, "artifacts")
    os.makedirs(os.path.join(arts, "flake-autopilot-input"))
    run = {"run_id": 42538087111, "url": RUN, **({"head_sha": "ef76", "release": release} if release else {})}
    with open(os.path.join(arts, "flake-autopilot-input", "groups.json"), "w") as f:
        json.dump({"run": run, "selected": groups, "skipped": [], "stop_reason": stop_reason}, f)
    for i, (label, result) in enumerate(answers):
        d = os.path.join(arts, f"flake-autopilot-agent-{i}")
        os.makedirs(d)
        with open(os.path.join(d, "agent-input.json"), "w") as f:
            json.dump({"group": {"label": label}}, f)
        with open(os.path.join(d, "agent-result.json"), "w") as f:
            json.dump(result, f)
    return arts


class ReportTest(unittest.TestCase):
    def run_report(self, send, env, groups, answers, stop_reason="", known=None, release=None, run_url="https://x/run"):
        with tempfile.TemporaryDirectory() as tmp:
            arts = write_run(tmp, groups, answers, stop_reason, release)
            out = os.path.join(tmp, "o.json")
            argv = ["--mode", "report", "--repo", REPO, "--groups", os.path.join(arts, "flake-autopilot-input", "groups.json"),
                    "--answers-dir", arts, "--run-url", run_url, "--out", out]
            if known is not None:
                path = os.path.join(arts, "flake-autopilot-input", "known.json")
                if known == "truncated":
                    with open(path, "w") as f:
                        f.write('{"specs": {"A o')
                elif known != "missing":
                    with open(path, "w") as f:
                        json.dump(known, f)
                argv += ["--known", path]
            with mock.patch.object(slack_thread, "gh_api", api), mock.patch.object(slack_thread, "ReleaseLine", FakeLine):
                code = main(argv, send=send, env=env)
            with open(out) as f:
                return code, json.load(f)

    def test_a_release_run_keeps_each_spec_s_answer_even_under_one_feature(self):
        spec = lambda name, history: {"label": "feature: storage", "spec": name, "specs": [{"full_name": name, "history": history}]}  # noqa: E731
        groups = [spec("Storage snapshots a <volume>", ["failed"] + ["passed"] * 13), spec("Storage restores a volume", ["failed", "failed"] + ["passed"] * 12)]
        flaky = {"classification": "flaky", "action_taken": "none", "escalated": False, "root_cause": "The wait is shorter than the snapshot takes"}
        tracked = {"classification": "bug", "action_taken": "none", "escalated": False, "ticket_url": "https://linear.app/loft/issue/ENGCP-2200/x", "root_cause": "The restore loses the claim"}
        with tempfile.TemporaryDirectory() as tmp:
            arts = write_run(tmp, groups, [], release=RELEASE)
            for i, (group, result) in enumerate(((groups[1], tracked), (groups[0], flaky))):
                d = os.path.join(arts, f"flake-autopilot-agent-{i}")
                os.makedirs(d)
                with open(os.path.join(d, "agent-input.json"), "w") as f:
                    json.dump({"group": {"label": group["label"], "spec": group["spec"]}}, f)
                with open(os.path.join(d, "agent-result.json"), "w") as f:
                    json.dump(result, f)
            answers = slack_thread.load_answers(groups, arts)
        self.assertEqual([(a["spec"], a["result"]["classification"]) for a in answers], [("Storage snapshots a <volume>", "flaky"), ("Storage restores a volume", "bug")],
                         "two specs of one feature share a label; each keeps its own answer, in the selection's order")
        skipped = [{"label": "feature: storage", "spec": "Storage clones a volume", "specs": [], "covered": [{"full_name": "Storage clones a volume"}], "skipped": "open PR #7"}]
        text = report_text("1", groups, answers, "u", "", {}, skipped, repo=REPO, rel=FakeLine()).split("\n")
        self.assertEqual(text, [
            "🤖 *Flake fixer report* · `v5.0.0-rc.7` nightly run 1, triage only", "3 failed specs in 3 groups", "",
            "• *storage* → *flaky test*, no fix on main yet",
            "• *storage* → *already tracked in* <https://linear.app/loft/issue/ENGCP-2200/x|ENGCP-2200>, nothing new filed",
            "• *storage* → *skipped*, open PR #7", "",
            "<u|Autopilot run> · cc @qa-team"])
        self.assertEqual(slack_thread.load_answers([{"label": "feature: storage"}], ""), [{"label": "feature: storage", "result": None}], "a group on main has no spec key")

    def test_a_release_run_with_no_alert_starts_a_thread_a_mention_there_can_run_again(self):
        groups = [{"label": "feature: auto-nodes", "specs": [{"full_name": "A one", "history": ["failed"] + ["passed"] * 13}]}]
        answers = [("feature: auto-nodes", {"classification": "bug", "action_taken": "none", "escalated": True, "owner_team": "ENGCP",
                                            "root_cause": "Karpenter never creates the node claim"})]
        env = {"SLACK_BOT_TOKEN": TOKEN, "SLACK_QA_GROUP": "S0QATEAM", "SLACK_TEAM_GROUPS": "ENGCP=S0CP"}
        send = FakeSlack([page([])], post=[{"ok": True, "ts": "7.0"}, {"ok": True, "ts": "7.1"}])
        code, result = self.run_report(send, env, groups, answers, release=RELEASE, run_url=AUTOPILOT_RUN)
        root, details = send.posts()
        self.assertEqual((code, result["posted"], result["ts"]), (0, True, "7.0"))
        self.assertEqual(result["reason"], "no alert for nightly run 42538087111 in the channel, posted the report as its own message")
        self.assertNotIn("thread_ts", root[1], "a message of its own, not a reply")
        self.assertEqual(root[1]["text"].split("\n"), [
            f"🤖 *Flake fixer report* · `v5.0.0-rc.7` <{RUN}|nightly run 42538087111>, triage only", "1 failed spec in 1 group", "",
            "• *auto-nodes* → *product bug*, no issue filed. <!subteam^S0CP> should look. Details on the run page",
            "", f"cc {QA}"])
        self.assertEqual(set(SLACK_START.findall(root[1]["text"])), {"42538087111"},
                         "the Slack bot starts a run from a mention only when the thread's first message links one run")
        self.assertEqual((details[1]["thread_ts"], details[1]["text"]), ("7.0", f"<{AUTOPILOT_RUN}|Autopilot run>"))
        own = reply(root[1]["text"], "7.0")
        thread = [own, reply(details[1]["text"], "7.1"), {"type": "message", "bot_id": "B0AIBOT", "ts": "7.2", "text": f"Started flake autopilot: <{NEXT_RUN}|view run>."}]
        send = FakeSlack([page([own])])
        send.replies = {"ok": True, "messages": thread}
        _, result = self.run_report(send, env, groups, answers, release=RELEASE, run_url=AUTOPILOT_RUN)
        self.assertEqual((result["posted"], send.posts(), result["reason"]), (False, [], "the thread already carries this autopilot run's report, nothing posted"),
                         "a retry of the same run posts nothing twice")
        send = FakeSlack([page([own])])
        send.replies = {"ok": True, "messages": thread}
        _, result = self.run_report(send, env, groups, answers, release=RELEASE, run_url=NEXT_RUN)
        (post,) = send.posts()
        self.assertEqual((result["posted"], post[1]["thread_ts"]), (True, "7.0"), "the run the mention started reports in the thread")
        self.assertEqual(post[1]["text"].split("\n")[-1], f"<{NEXT_RUN}|Autopilot run> · cc {QA}")
        send = FakeSlack([page([])])
        _, result = self.run_report(send, env, groups, answers)
        self.assertEqual((result["posted"], send.posts(), result["reason"]), (False, [], "no alert for nightly run 42538087111 in the channel, nothing posted"),
                         "a run on main still needs the nightly's alert")

    def test_a_re_run_after_the_link_reply_failed_posts_only_the_link_and_a_queued_run_its_whole_report(self):
        groups = [{"label": "feature: auto-nodes", "specs": [{"full_name": "A one", "history": ["failed"] + ["passed"] * 13}]}]
        answers = [("feature: auto-nodes", {"classification": "infra", "action_taken": "none", "root_cause": "The runner lost its network"})]
        env = {"SLACK_BOT_TOKEN": TOKEN, "SLACK_QA_GROUP": "S0QATEAM"}
        send = FakeSlack([page([])], post=[{"ok": True, "ts": "7.0"}, {"ok": False, "error": "fatal_error"}])
        with self.assertRaises(RuntimeError):
            self.run_report(send, env, groups, answers, release=RELEASE, run_url=AUTOPILOT_RUN)
        root, failed = send.posts()
        self.assertEqual(("thread_ts" in root[1], failed[1]["thread_ts"]), (False, "7.0"), "the report landed as its own message, the reply with the run's link did not")
        self.assertEqual(json.loads(root[1]["metadata"]), {"event_type": "flake_autopilot_report", "event_payload": {"run_url": AUTOPILOT_RUN}},
                         "the message carries the run that posted it where no reader sees it")
        self.assertEqual(set(SLACK_START.findall(root[1]["text"])), {"42538087111"}, "its text still links the nightly alone")
        own = dict(reply(root[1]["text"], "7.0"), metadata=json.loads(root[1]["metadata"]))
        send = FakeSlack([page([own])], post=[{"ok": True, "ts": "7.1"}])
        send.replies = {"ok": True, "messages": [own]}
        code, result = self.run_report(send, env, groups, answers, release=RELEASE, run_url=AUTOPILOT_RUN)
        (post,) = send.posts()
        self.assertEqual((code, result["posted"], result["thread_ts"], result["ts"]), (0, True, "7.0", "7.1"))
        self.assertEqual((post[1]["thread_ts"], post[1]["text"]), ("7.0", f"<{AUTOPILOT_RUN}|Autopilot run>"), "the re-run posts the missing link, not a second report")
        self.assertEqual(result["reason"], "the thread's first message is this run's report, posted the run's link it was missing")
        self.assertEqual([c[1].get("include_all_metadata") for c in send.calls if c[0] == "conversations.replies"], ["true"], "the thread is read with its metadata")
        send = FakeSlack([page([own])])
        send.replies = {"ok": True, "messages": [own, reply(post[1]["text"], "7.1")]}
        _, result = self.run_report(send, env, groups, answers, release=RELEASE, run_url=AUTOPILOT_RUN)
        self.assertEqual((result["posted"], send.posts()), (False, []), "with the link in place a further re-run posts nothing")
        queued = [("feature: auto-nodes", {"classification": "bug", "action_taken": "none", "escalated": True, "owner_team": "ENGCP", "root_cause": "Karpenter never creates the node claim"})]
        send = FakeSlack([page([own])])
        send.replies = {"ok": True, "messages": [own]}
        _, result = self.run_report(send, env, groups, queued, release=RELEASE, run_url=NEXT_RUN)
        (post,) = send.posts()
        self.assertEqual((result["posted"], post[1]["thread_ts"]), (True, "7.0"))
        self.assertEqual(post[1]["text"].split("\n")[3:], ["• *auto-nodes* → *product bug*, no issue filed. A person should look. Details on the run page", "", f"<{NEXT_RUN}|Autopilot run> · cc {QA}"],
                         "a run queued for the same nightly, whose report the first run's message is not, posts its whole report under it")
        plain = reply(root[1]["text"], "7.0")
        send = FakeSlack([page([plain])])
        send.replies = {"ok": True, "messages": [plain]}
        _, result = self.run_report(send, env, groups, answers, release=RELEASE, run_url=AUTOPILOT_RUN)
        self.assertTrue(result["posted"] and send.posts()[0][1]["text"].endswith(f"<{AUTOPILOT_RUN}|Autopilot run> · cc {QA}"), "a report without metadata is nobody's: the whole report again")
        send = FakeSlack([page([])], post=[{"ok": True, "ts": "8.0"}, {"ok": False, "error": "fatal_error"}])
        with self.assertRaises(RuntimeError):
            self.run_report(send, env, [], [], stop_reason="too-many-failures: 23 specs failed, limit 8", release=RELEASE, run_url=AUTOPILOT_RUN)
        note = send.posts()[0][1]
        stopped = dict(reply(note["text"], "8.0"), metadata=json.loads(note["metadata"]))
        send = FakeSlack([page([stopped])], post=[{"ok": True, "ts": "8.1"}])
        send.replies = {"ok": True, "messages": [stopped]}
        _, result = self.run_report(send, env, [], [], stop_reason="too-many-failures: 23 specs failed, limit 8", release=RELEASE, run_url=AUTOPILOT_RUN)
        (post,) = send.posts()
        self.assertEqual((result["posted"], post[1]["thread_ts"], post[1]["text"]), (True, "8.0", f"<{AUTOPILOT_RUN}|Autopilot run>"), "a stop note is completed the same way")

    def test_a_release_run_with_an_alert_replies_in_its_thread_and_a_stopped_one_says_so(self):
        groups = [{"label": "feature: auto-nodes", "specs": [1]}]
        answers = [("feature: auto-nodes", {"classification": "infra", "action_taken": "none", "root_cause": "The runner lost its network"})]
        env = {"SLACK_BOT_TOKEN": TOKEN}
        send = FakeSlack([page([alert("5.0", RUN)])])
        send.replies = {"ok": True, "messages": [alert("5.0", RUN)]}
        _, result = self.run_report(send, env, groups, answers, release=RELEASE)
        (post,) = send.posts()
        self.assertEqual((result["posted"], post[1]["thread_ts"]), (True, "5.0"))
        self.assertIn(f"`v5.0.0-rc.7` <{RUN}|nightly run 42538087111>", post[1]["text"])
        self.assertIn("• *auto-nodes* → *infra*, nothing filed", post[1]["text"])
        send = FakeSlack([page([])])
        _, result = self.run_report(send, env, [], [], stop_reason="too-many-failures: 23 specs failed, limit 8", release=RELEASE)
        post, details = send.posts()
        self.assertEqual(post[1]["text"], f"⏭️ *Flake fixer* skipped <{RUN}|nightly run 42538087111> on `v5.0.0-rc.7` (release-5.0): "
                                          "too many failures (23 specs failed, limit 8), that is infra, not flakes.")
        self.assertEqual((details[1]["thread_ts"], details[1]["text"]), ("1794200001.000200", "<https://x/run|Autopilot run>"))

    def test_the_report_names_every_group_in_the_selection_s_order_and_posts_once(self):
        groups = [{"label": "node-provider: metal3", "specs": [1, 2]}, {"label": "feature: kubectl-shell", "specs": [1]}, {"label": "integration: argocd", "specs": [1]}]
        answers = [("integration: argocd", {"classification": "bug", "action_taken": "ticket", "escalated": True, "owner_team": "ENGPLAT",
                                            "ticket_url": "https://linear.app/loft/issue/ENGQA-2114/x", "root_cause": "Restart marks a healthy app InvalidConnector"}),
                   ("node-provider: metal3", {"classification": "infra", "action_taken": "none", "root_cause": "Ironic could not reach cloud-images"})]
        send = FakeSlack([page([alert("5.0", RUN)])])
        env = {"SLACK_BOT_TOKEN": TOKEN, "SLACK_QA_GROUP": "S0QATEAM", "SLACK_TEAM_GROUPS": "ENGPLAT=S0PLAT"}
        code, result = self.run_report(send, env, groups, answers)
        self.assertEqual((code, result["posted"], result["mode"], result["thread_ts"]), (0, True, "report", "5.0"))
        (post,) = send.posts()
        self.assertEqual(post[1]["text"].split("\n"), [
            f"🤖 *Flake fixer report* · <{RUN}|nightly run 42538087111>", "4 failed specs in 3 groups", "",
            "• *metal3* → *infra*, Ironic could not reach cloud-images. Nothing filed",
            "• *kubectl-shell* → *no answer*, the fixer step failed, see the run",
            "• *argocd* → *product bug*, filed <https://linear.app/loft/issue/ENGQA-2114/x|ENGQA-2114> for <!subteam^S0PLAT>. Restart marks a healthy app InvalidConnector",
            "", f"<https://x/run|Autopilot run> · cc {QA}"])
        send = FakeSlack([page([alert("5.0", RUN)])], replies=[{"ts": "6.0", "text": "Flake fixer report for nightly run 42538087111: 4 failed specs"}])
        _, result = self.run_report(send, env, groups, answers)
        self.assertEqual((result["posted"], send.posts()), (False, []), "a report in the old shape still counts")
        send = FakeSlack([page([alert("5.0", RUN)])], replies=[{"ts": "6.0", "text": report_text("42538087111", groups, [], "u", "", {}, nightly_url=RUN)}])
        _, result = self.run_report(send, env, groups, answers)
        self.assertEqual((result["posted"], send.posts()), (False, []), "a report in the new shape too")
        send = FakeSlack([page([alert("5.0", RUN)])], replies=[{"ts": "6.0", "text": report_text("425380871110", groups, [], "u", "", {}, nightly_url=RUN)}])
        _, result = self.run_report(send, env, groups, answers)
        self.assertTrue(result["posted"], "another nightly's report, with this run id as a prefix, is not this one's")

    def test_the_report_reads_known_json_and_a_missing_one_reads_as_a_failed_lookup(self):
        groups = [{"label": "integration: argocd", "specs": [{"full_name": "A one", "fails_in_window": 2, "history": ["failed"] * 2 + ["passed"] * 12}]}]
        answers = [("integration: argocd", {"classification": "flaky", "action_taken": "pr", "pr_url": PR_URL, "reason": "Rule 2."})]
        known = {"specs": {"A one": {"flags": {"open_issue": "ENGAPPS-1214"}, "issues": [{"id": "ENGAPPS-1214", "url": "https://linear.app/loft/issue/ENGAPPS-1214/x", "created_at": "2026-11-11T19:32:41Z"}]}}}
        env = {"SLACK_BOT_TOKEN": TOKEN}
        send = FakeSlack([page([alert("5.0", RUN)])])
        self.run_report(send, env, groups, answers, known=known)
        (post,) = send.posts()
        self.assertIn(f"<{PR_URL}|PR #42> is being verified · failed 2 of the last 14 nights · <https://linear.app/loft/issue/ENGAPPS-1214/x|ENGAPPS-1214> open since Nov 11", post[1]["text"])
        send = FakeSlack([page([alert("5.0", RUN)])])
        self.run_report(send, env, groups, answers, known="missing")
        (post,) = send.posts()
        self.assertIn("is being verified · failed 2 of the last 14 nights · the ticket lookup failed, check Linear by hand", post[1]["text"],
                      "the lookup step was killed before it wrote the file: the spec is not untracked")
        send = FakeSlack([page([alert("5.0", RUN)])])
        self.run_report(send, env, groups, answers, known={"specs": {"Some other spec": {"flags": {}}}})
        (post,) = send.posts()
        self.assertIn("the ticket lookup failed, check Linear by hand", post[1]["text"], "a partial file, killed between specs: the specs it never reached are not untracked")
        send = FakeSlack([page([alert("5.0", RUN)])])
        code, _ = self.run_report(send, env, groups, answers, known="truncated")
        (post,) = send.posts()
        self.assertEqual(code, 0)
        self.assertIn("the ticket lookup failed, check Linear by hand", post[1]["text"], "a file cut mid-write: the report still posts, and says the lookup was unavailable")

    def test_a_stopped_run_posts_the_stop_note_instead_and_only_once(self):
        send = FakeSlack([page([alert("5.0", RUN)])])
        code, result = self.run_report(send, {"SLACK_BOT_TOKEN": TOKEN}, [], [], stop_reason="suite-failure: the platform never became ready")
        self.assertEqual((code, result["posted"]), (0, True))
        (post,) = send.posts()
        self.assertEqual(post[1]["text"], f"⏭️ *Flake fixer* skipped <{RUN}|nightly run 42538087111>: suite-level failure (the platform never became ready), not spec flakes. <https://x/run|Autopilot run>")
        send = FakeSlack([page([alert("5.0", RUN)])], replies=[{"ts": "6.0", "text": "Flake fixer skipped nightly run 42538087111: suite-level failure (x), not spec flakes. Details: u"}])
        _, result = self.run_report(send, {"SLACK_BOT_TOKEN": TOKEN}, [], [], stop_reason="suite-failure: x")
        self.assertEqual((result["posted"], send.posts()), (False, []), "a stop note in the old shape still counts")
        send = FakeSlack([page([alert("5.0", RUN)])], replies=[{"ts": "6.0", "text": stopped_text("42538087111", "x", "u", RUN)}])
        _, result = self.run_report(send, {"SLACK_BOT_TOKEN": TOKEN}, [], [], stop_reason="suite-failure: x")
        self.assertEqual((result["posted"], send.posts()), (False, []), "a stop note in the new shape too")
        send = FakeSlack([page([alert("5.0", RUN)])], replies=[{"ts": "6.0", "text": stopped_text("425380871110", "x", "u", RUN)}])
        _, result = self.run_report(send, {"SLACK_BOT_TOKEN": TOKEN}, [], [], stop_reason="suite-failure: x")
        self.assertTrue(result["posted"], "another nightly's stop note, with this run id as a prefix, is not this one's")

    def test_an_unparsable_answer_costs_its_line_not_the_report(self):
        groups = [{"label": "a", "specs": [1]}, {"label": "b", "specs": [1]}, {"label": "c", "specs": [1]}]
        send = FakeSlack([page([alert("5.0", RUN)])])
        with tempfile.TemporaryDirectory() as tmp:
            arts = write_run(tmp, groups, [("c", {"classification": "infra", "action_taken": "none", "reason": "x"})])
            for i, (label, raw) in enumerate((("a", "not json {"), ("b", "[1, 2]")), start=5):
                d = os.path.join(arts, f"flake-autopilot-agent-{i}")
                os.makedirs(d)
                with open(os.path.join(d, "agent-input.json"), "w") as f:
                    json.dump({"group": {"label": label}}, f)
                with open(os.path.join(d, "agent-result.json"), "w") as f:
                    f.write(raw)
            out = os.path.join(tmp, "o.json")
            with mock.patch.object(slack_thread, "gh_api", api):
                code = main(["--mode", "report", "--repo", REPO, "--groups", os.path.join(arts, "flake-autopilot-input", "groups.json"),
                             "--answers-dir", arts, "--run-url", "u", "--out", out], send=send, env={"SLACK_BOT_TOKEN": TOKEN})
        self.assertEqual(code, 0)
        (post,) = send.posts()
        self.assertEqual(post[1]["text"].split("\n")[3:6], ["• *a* → *no answer*, the fixer step failed, see the run", "• *b* → *no answer*, the fixer step failed, see the run", "• *c* → *infra*, x. Nothing filed"])

    def test_a_selection_without_a_run_posts_nowhere(self):
        send = FakeSlack([page([alert("5.0", RUN)])])
        with tempfile.TemporaryDirectory() as tmp:
            arts = write_run(tmp, [], [])
            with open(os.path.join(arts, "flake-autopilot-input", "groups.json"), "w") as f:
                json.dump({"run": {}, "selected": [], "skipped": []}, f)
            out = os.path.join(tmp, "o.json")
            code = main(["--mode", "report", "--repo", REPO, "--groups", os.path.join(arts, "flake-autopilot-input", "groups.json"), "--answers-dir", arts, "--out", out], send=send, env={"SLACK_BOT_TOKEN": TOKEN})
            with open(out) as f:
                result = json.load(f)
        self.assertEqual((code, result["posted"], send.calls), (0, False, []), "an empty run URL would match any alert")
        self.assertEqual(result["reason"], "groups.json names no nightly run, nothing posted")

    def test_the_report_reads_the_thread_first_so_a_verification_that_ended_is_not_promised(self):
        groups = [{"label": "feature: kubectl-shell", "specs": [1]}]
        answers = [("feature: kubectl-shell", {"classification": "flaky", "action_taken": "pr", "pr_url": PR_URL, "reason": "Rule 2."})]
        send = FakeSlack([page([alert("5.0", RUN)])], replies=[reply(f"kubectl-shell: PR #42 needs a person: files outside e2e. {PR_URL}", "6.0"),
                                                                 {"type": "message", "user": "U0PIOTR", "ts": "6.1", "text": "Does PR #43 needs a person too?"}])
        _, result = self.run_report(send, {"SLACK_BOT_TOKEN": TOKEN}, groups, answers)
        self.assertTrue(result["posted"])
        (post,) = send.posts()
        self.assertIn(f"• *kubectl-shell* → *fix written*, <{PR_URL}|PR #42> needs a person, see above", post[1]["text"])
        self.assertEqual([c[0] for c in send.calls], ["conversations.history", "conversations.replies", "chat.postMessage"], "one read of the thread serves the states and the dedupe")


class ScriptTest(unittest.TestCase):
    """The script as the workflow runs it, with a stub `gh` on PATH that answers the two reads."""

    def run_script(self, d, env):
        stub = os.path.join(d, "gh")
        with open(stub, "w") as f:
            f.write("#!/bin/sh\ncase \"$1 $2\" in\n"
                    f"  \"api repos/{REPO}/pulls/42\") printf '%s' '{json.dumps(PR)}';;\n"
                    f"  \"api repos/{REPO}/actions/runs/42538087111\") printf '%s' '{{\"created_at\": \"{STARTED}\"}}';;\n"
                    "  *) echo \"unexpected $*\" >&2; exit 1;;\nesac\n")
        os.chmod(stub, 0o755)
        out = os.path.join(d, "o.json")
        proc = subprocess.run([sys.executable, SCRIPT, "--repo", REPO, "--pr", "42", "--out", out], capture_output=True, text=True,
                              env={**os.environ, "PATH": d + os.pathsep + os.environ["PATH"], **env})
        return proc, out

    def test_a_network_error_becomes_a_warning_and_exit_one_without_the_token(self):
        with tempfile.TemporaryDirectory() as d:
            proc, out = self.run_script(d, {"SLACK_BOT_TOKEN": TOKEN, "SLACK_API_URL": "http://127.0.0.1:1/"})
        self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
        self.assertIn("::warning::flake-autopilot: Slack reply failed:", proc.stdout)
        self.assertNotIn("Traceback", proc.stderr)
        self.assertNotIn(TOKEN, proc.stdout + proc.stderr)
        self.assertFalse(os.path.exists(out))

    def test_without_a_token_the_script_exits_zero_and_says_so(self):
        with tempfile.TemporaryDirectory() as d:
            proc, out = self.run_script(d, {"SLACK_BOT_TOKEN": ""})
            with open(out) as f:
                result = json.load(f)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("no Slack bot token, nothing posted", proc.stdout)
        self.assertFalse(result["posted"])



TICKET_PR = dict(PR, body="Opened by the flake fixer bot for [ENGQA-1392](https://linear.app/loft/issue/ENGQA-1392) after nightly run "
                          f"[42538087111]({RUN}). Draft until a person reviews it.\n\n## Spec\n\n`x`\n")


class TicketRouteTest(unittest.TestCase):
    def test_ticket_of_reads_only_the_first_line(self):
        self.assertEqual(slack_thread.ticket_of(TICKET_PR["body"]), ("ENGQA-1392", "https://linear.app/loft/issue/ENGQA-1392"))
        self.assertEqual(slack_thread.ticket_of(PR["body"]), (None, None))
        self.assertEqual(slack_thread.ticket_of("## Issue\nOpened by the flake fixer bot for [ENGQA-1](https://linear.app/loft/issue/ENGQA-1)"), (None, None))
        self.assertEqual(slack_thread.ticket_of(None), (None, None))

    def test_ticket_of_reads_the_line_below_the_status_block_the_verification_puts_on_top(self):
        import verify_fix
        want = ("ENGQA-1392", "https://linear.app/loft/issue/ENGQA-1392")
        once = verify_fix.with_status(TICKET_PR["body"], "⏳ **Status:** draft, being verified.")
        self.assertTrue(once.startswith(verify_fix.STATUS_START), "the first verification step puts the block on top")
        self.assertEqual(slack_thread.ticket_of(once), want, "without this every reply after the first went to Slack and the merge moved no ticket")
        self.assertEqual(slack_thread.ticket_of(verify_fix.with_status(once, "✅ **Status:** verified in round 1, ready for review.")), want, "the block is replaced, not stacked")
        self.assertEqual(slack_thread.ticket_of(verify_fix.with_status(PR["body"], "⏳ **Status:** draft, being verified.")), (None, None), "a nightly's PR names no ticket")
        lower = verify_fix.with_status("## Spec\n`x`\n\n" + TICKET_PR["body"], "⏳ **Status:** draft.")
        self.assertEqual(slack_thread.ticket_of(lower), (None, None), "still only the first line of the body proper")

    def test_a_ticket_pr_that_carries_the_status_block_still_replies_on_the_ticket(self):
        import linear_ticket
        import verify_fix
        marked = dict(TICKET_PR, body=verify_fix.with_status(TICKET_PR["body"], "✅ **Status:** verified in round 1, ready for review."))
        send, seen = FakeSlack([]), []

        def follow_up(m, ticket_id, text, pr, token, dry_run, pr_body=""):
            seen.append(ticket_id)
            return {"ticket": ticket_id, "body": "the reply\n", "dry_run": dry_run, "posted": True, "reason": "ok"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(linear_ticket, "follow_up", follow_up), \
                mock.patch.object(slack_thread, "gh_api", lambda path: marked if path.endswith("/pulls/42") else self.fail(f"read {path}")):
            code = main(["--mode", "handover", "--repo", REPO, "--pr", "42", "--label", "feature: alpha", "--out", os.path.join(tmp, "o.json")],
                        send=send, env={"LINEAR_TOKEN": "tok", "LINEAR_DRY_RUN": "false", "SLACK_BOT_TOKEN": TOKEN})
        self.assertEqual((code, seen, send.calls), (0, ["ENGQA-1392"], []), "the hand-over goes to the ticket, the nightly's thread hears nothing")

    def run_ticket(self, env, mode="handover"):
        import linear_ticket
        send, seen = FakeSlack([]), []

        def follow_up(m, ticket_id, text, pr, token, dry_run, pr_body=""):
            self.assertEqual(pr_body, TICKET_PR["body"], "the reply gets the PR's description, which carries who asked")
            seen.append((m, ticket_id, pr, token, dry_run, text))
            return {"ticket": ticket_id, "body": "the reply\n", "dry_run": dry_run, "posted": not dry_run, "reason": f"the PR is for {ticket_id}"}
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(linear_ticket, "follow_up", follow_up):
            with mock.patch.object(slack_thread, "gh_api", lambda path: TICKET_PR if path.endswith("/pulls/42") else self.fail(f"read {path}")):
                code = main(["--mode", mode, "--repo", REPO, "--pr", "42", "--label", "feature: alpha", "--out", os.path.join(tmp, "o.json"), "--summary", os.path.join(tmp, "s.md")], send=send, env=env)
            with open(os.path.join(tmp, "o.json")) as f:
                result = json.load(f)
            summary = open(os.path.join(tmp, "s.md")).read()
        return code, send, seen, result, summary

    def test_a_ticket_pr_replies_on_the_ticket_and_never_in_slack(self):
        for env in ({"LINEAR_TOKEN": "tok", "LINEAR_DRY_RUN": "false"}, {"LINEAR_TOKEN": "tok", "LINEAR_DRY_RUN": "false", "SLACK_BOT_TOKEN": TOKEN}):
            code, send, seen, result, summary = self.run_ticket(env)
            self.assertEqual(code, 0)
            self.assertEqual(send.calls, [], "the nightly's thread hears nothing of a ticket run")
            (m, ticket_id, pr, token, dry_run, text), = seen
            self.assertEqual((m, ticket_id, pr, token, dry_run), ("handover", "ENGQA-1392", 42, "tok", False))
            self.assertIn("*alpha* · <https://github.com/loft-sh/loft-enterprise/pull/42|PR #42> is ready for review", text)
            self.assertEqual((result["posted"], result["ticket"]), (True, "ENGQA-1392"))
            self.assertIn("> the reply", summary)

    def test_without_the_write_token_it_is_a_dry_run(self):
        _, _, seen, result, _ = self.run_ticket({"LINEAR_TOKEN": "fallback"}, mode="needs-person")
        self.assertEqual((seen[0][0], seen[0][3], seen[0][4], result["posted"]), ("needs-person", "", True, False))

    def test_the_reply_is_written_with_a_token_minted_for_the_run_and_a_dry_run_mints_none(self):
        import ticket_spec
        creds = {"QA_BOT_CLIENT_ID": "client", "QA_BOT_CLIENT_SECRET": "s3cret", "SLACK_BOT_TOKEN": TOKEN}
        with mock.patch.object(ticket_spec, "mint_token", return_value="minted") as mint:
            _, send, seen, result, _ = self.run_ticket(dict(creds, LINEAR_DRY_RUN="false"))
            mint.assert_called_once_with("client", "s3cret")
            self.assertEqual((seen[0][3], seen[0][4], result["posted"], send.calls), ("minted", False, True, []))
            mint.reset_mock()
            _, send, seen, result, _ = self.run_ticket(dict(creds, LINEAR_DRY_RUN="true"))
            mint.assert_not_called()
            self.assertEqual((seen[0][3], seen[0][4], result["posted"], send.calls), ("", True, False, []))

class WorkflowTest(unittest.TestCase):
    def step(self, text, name):
        start = text.index(f"      - name: {name}")
        end = text.find("      - name:", start + 1)
        return text[start:end if end > 0 else len(text)]

    def test_the_verify_workflow_replies_after_the_hand_over_and_when_a_person_is_needed_and_never_fails_on_slack(self):
        with open(VERIFY) as f:
            text = f.read()
        self.assertIn("        id: handover\n", text)
        hand = self.step(text, "Reply in the nightly's Slack thread")
        self.assertIn("if: ${{ !cancelled() && steps.handover.outcome == 'success' }}", hand)
        self.assertIn('slack_thread.py" --mode handover --repo "$GITHUB_REPOSITORY" --pr "$PR_NUMBER" --label "$GINKGO_LABEL" --verify "$WORK_DIR/verify.json"', hand)
        self.assertEqual(text.count("      - name: Say in the nightly's Slack thread that a person is needed"), 2, "one in the verify job, one in the revise job")
        self.assertIn("if: ${{ !cancelled() && steps.verify.outputs.needs-person == 'true' }}", text)
        self.assertIn("if: ${{ !cancelled() && steps.next.outputs.needs-person == 'true' }}", text)
        self.assertIn('--next-round --max-rounds 3 --out "$WORK_DIR/verify.json" --agent-result "$WORK_DIR/agent-result.json" --github-output "$GITHUB_OUTPUT"', text)
        for name in ("Reply in the nightly's Slack thread", "Say in the nightly's Slack thread that a person is needed"):
            step = self.step(text, name)
            for line in ("continue-on-error: true", "SLACK_BOT_TOKEN: ${{ secrets.slack-bot-token }}", "SLACK_CHANNEL: ${{ inputs.slack-channel }}",
                         "QA_BOT_CLIENT_ID: ${{ secrets.qa-bot-client-id }}", "QA_BOT_CLIENT_SECRET: ${{ secrets.qa-bot-client-secret }}", "LINEAR_DRY_RUN: ${{ secrets.qa-bot-client-secret == '' }}",
                         "SLACK_QA_GROUP: ${{ inputs.slack-qa-group }}", "GINKGO_LABEL: ${{ inputs.ginkgo-label }}", "GH_TOKEN: ${{ github.token }}", "PR_NUMBER: ${{ inputs.pr-number }}"):
                self.assertIn(line, step, f"{name}: {line}")

    def test_the_autopilot_reports_in_the_thread_after_every_fixer_and_also_when_the_run_stopped(self):
        with open(AUTOPILOT) as f:
            text = f.read()
        job = text[text.index("  report:\n"):]
        self.assertIn("needs: [select, rerun, fix]", job)
        self.assertIn("if: ${{ !cancelled() && needs.select.result == 'success' && needs.select.outputs.report-found == 'true' }}", job,
                      "runs after failed fixers and when no group was selected; not when there was no report (no artifact then) and not when the run was cancelled")
        self.assertIn("      report-found: ${{ steps.report.outputs.report-found || 'false' }}\n", text, "select exports whether the input artifact exists")
        self.assertIn("pattern: flake-autopilot-*", job)
        by_name = "          name: flake-autopilot-input\n          path: ${{ runner.temp }}/flake-autopilot/artifacts/flake-autopilot-input\n"
        self.assertIn(by_name, job, "the selection comes by name into its own folder: a pattern that matches one artifact alone extracts it flat, "
                                    "and the report then found no groups.json (nightly 45293910505, every spec skipped for an open PR)")
        self.assertLess(job.index(by_name), job.index("pattern: flake-autopilot-*"))
        self.assertEqual(text.count(by_name), 3, "the ticket-verdict and ticket-answer jobs read the same path")
        self.assertIn("continue-on-error: true", job)
        self.assertIn("SLACK_TEAM_GROUPS: ${{ inputs.slack-team-groups }}", job)
        self.assertIn('slack_thread.py" --mode report --repo "$GITHUB_REPOSITORY" --groups "$ARTIFACTS/flake-autopilot-input/groups.json" --answers-dir "$ARTIFACTS" --run-url "$RUN_URL" --known "$ARTIFACTS/flake-autopilot-input/known.json"', job)
        self.assertIn("      actions: read\n", job, "the thread lookup reads the nightly run")
        self.assertNotIn("pull-requests: write", job)


if __name__ == "__main__":
    unittest.main()
