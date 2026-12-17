#!/usr/bin/env python3
"""Ticket mode, the answer: one comment on the ticket, a headline, labeled lines and titled paragraphs, that mentions the person who asked,
and the state the verdict or the fixer's answer calls for; later the verification replies land on the same ticket,
and a merged fix moves it to Ready for Release. While the fixer works on a test that still fails the ticket is In
Progress, and it goes back where it was when no fix PR comes out. When the fixer finds that a merged pull request
already fixed the test and the nightlies since agree, the ticket closes as fixed.
It writes as the QA Bot, with a token minted for the run. Without a token, or with --dry-run, it renders the answer
and writes nothing."""

import argparse
import json
import os
import re
import subprocess
import sys

from agent_result import BOT_BRANCH_PREFIX, TICKET_URL, pr_url_pattern
from known_issues import requester_in
from collect_nightly import FAIL_STATES, gh_api, write_output
from slack_thread import ISSUE_ID, REJECTED, doubt, fixed_by, fixed_ref, load_answers, ticket_of, whole_sentences
from ticket_group import MIN_PASSES_ON_A_GUESS, MIN_PASSES_SINCE_FIX, NOT_RUNNING, fixed_verdict
from ticket_spec import linear_query, linear_token

PROFILE = "https://linear.app/loft/profiles/{}"
CLOSED = ("completed", "canceled")
MERGED_STATE = "Ready for Release"
RELEASED_STATE = "Released"
STARTED_STATE = "In Progress"
NOT_STARTED = ("triage", "backlog", "unstarted")
MAX_MATCHES = 10
RAN = ("absent", "no-report")
SPEC_LINE = "Add a line `Spec: <full test name>` to the description, then {again}."
TITLE = "🤖 **Flake fixer report**"
NOTHING_FIXED = "No fix from me. Needs a person to decide what happens next."
FIX_OPENED = "I opened a fix PR. It is being verified."
REPLY_HERE = "I reply here when the PR is ready for review or needs a person."
CLASS_WORDS = {"bug": "a product bug, not a flaky test", "unclear": "could be a flaky test or a product bug, I could not tell",
               "flaky": "a flaky test, no fix written", "infra": "an infrastructure problem, not the test"}
BY_HAND = "run the [Flake autopilot workflow](https://github.com/{repo}/actions/workflows/flake-autopilot.yaml) by hand with `issue-id` `{ticket}`"
PR_OPEN = "The ticket stays open while that PR is open. After it is merged, {again} and I check once more."
UNREAD = "I could not check whether the fix is in a release yet. Later, {again} and I check once more."
COMES_BACK = "If it comes back, reopen this ticket and {again}."
MAX_TEXT_CHARS = 1200
TEAM_KEY = re.compile(r"[A-Z][A-Z0-9]{1,9}")
CC = re.compile(r"(?:^| · )cc (https://linear\.app/[\w-]+/profiles/\S+)$")
QUESTION_LEAD = re.compile(r"^question(?: for [^:?]{1,60})?:\s*", re.I)
USER_QUERY = "query($id: String!) { user(id: $id) { displayName } }"
STATES_QUERY = """query($id: String!) {
  issue(id: $id) { state { name type } team { states { nodes { id name type } } } }
}"""
COMMENT = "mutation($input: CommentCreateInput!) { commentCreate(input: $input) { success comment { url } } }"
MOVE = "mutation($id: String!, $input: IssueUpdateInput!) { issueUpdate(id: $id, input: $input) { success } }"
COMMENTS_QUERY = "query($id: String!) { issue(id: $id) { id state { name type } comments(last: 50) { nodes { body } } } }"
SLACK_LINK = re.compile(r"<(https?://[^|>\s]+)\|([^>]*)>")
SLACK_BOLD = re.compile(r"(?<![*\w])\*([^*\n]+)\*(?![*\w])")


def mention(token, user_id):
    """The requester's profile link, which Linear turns into a mention; "" when it cannot be looked up."""
    if not (token and user_id):
        return ""
    try:
        name = (linear_query(token, USER_QUERY, {"id": user_id}).get("user") or {}).get("displayName")
    except (OSError, RuntimeError, ValueError) as e:
        print(f"::warning::requester {user_id} could not be looked up, the answer has no mention: {e}", file=sys.stderr)
        return ""
    return PROFILE.format(name) if name else ""


def released(repo, pr):
    """(True, tag) when the fix's merge commit is in the newest release, (False, "") when it is not, and (None, "")
    when that could not be read: the ticket then moves as for not yet, and the answer says so."""
    try:
        tag = gh_api(f"repos/{repo}/releases/latest")["tag_name"]
        sha = gh_api(f"repos/{repo}/pulls/{pr['number']}")["merge_commit_sha"]
        return gh_api(f"repos/{repo}/compare/{tag}...{sha}")["status"] in ("behind", "identical"), tag
    except (subprocess.CalledProcessError, ValueError, KeyError, TypeError) as e:
        print(f"::warning::could not tell whether PR #{pr.get('number')} is released, it counts as not yet: {e}", file=sys.stderr)
        return None, ""


def to_md(text):
    """Slack's markup as Linear Markdown: links, bold, entities; the Slack group tag goes, the ticket notifies its own."""
    text = SLACK_LINK.sub(lambda m: f"[{m.group(2)}]({m.group(1)})", text)
    text = SLACK_BOLD.sub(r"**\1**", re.sub(r"<!subteam\^[^>]+>|@qa-team", "", text))
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&").rstrip() + "\n"


def fact(label, text):
    """One labeled line of the comment, for a fact that fits a line."""
    return f"- **{label}:** {text}"


def part(title, text):
    """One titled paragraph of the comment, for text that runs longer than a line."""
    return f"**{title}**\n{text}"


def fix_pr(res, repo):
    """True when the fixer's answer opened a pull request of this repository."""
    return res.get("action_taken") == "pr" and bool(pr_url_pattern(repo).match(res.get("pr_url") or "")) and res.get("pr_accepted") is not False


def asked(reason):
    """The question the fixer put to a person or a team in its reason, without a `Question for <team>:` lead; "" when
    no sentence of it ends in a question mark."""
    parts = [p.strip() for p in re.split(r"(?<=[.?])\s+|\n+", (reason or "").strip())]
    text = QUESTION_LEAD.sub("", next((p for p in parts if p.endswith("?")), ""))
    return text[:1].upper() + text[1:]


def differs(res):
    """How the failure the fixer worked on differs from the one the ticket describes, in its words; "" when it is the same."""
    return whole_sentences(res.get("differs_from_ticket"), MAX_TEXT_CHARS)


def found_parts(res, finding=False):
    """What the fixer found, in its own words and in whole sentences: the cause, then what it is not sure about. A
    finding without a doubt carries the fixer's reason instead, so it never comes without a why."""
    cause, note = whole_sentences(res.get("root_cause"), MAX_TEXT_CHARS), doubt(res, MAX_TEXT_CHARS)
    why = "" if note or not finding else whole_sentences(res.get("reason"), MAX_TEXT_CHARS)
    return [(title, text) for title, text in (("What I found", cause), ("Not sure", note), ("Fixer's reason", why)) if text]


def fixer_report(a, ticket_id, repo):
    """The fixer's answer as (labeled lines, titled paragraphs): the result in plain words and the team it would go
    to, then how the failure differs from the ticket's when it does, what the fixer found and is not sure about, and
    its question for a person. The ticket that asked is never `already tracked`, and an answer that claims a PR
    without a usable link says so."""
    res = a.get("result") or {}
    if not res:
        return [fact("Result", "the fixer step failed, see the run")], []
    opened = fix_pr(res, repo)
    if opened:
        facts = [fact("Fix", link("PR #" + pr_url_pattern(repo).match(res["pr_url"]).group(1), res["pr_url"]))]
    else:
        url = res.get("ticket_url") or ""
        m = ISSUE_ID.search(url) if TICKET_URL.match(url) else None
        other = link(m.group(1), url) if m and m.group(1) != ticket_id else ""
        kind = CLASS_WORDS.get(res.get("classification"), "no classification given")
        asks = bool(res.get("escalated")) or bool(REJECTED.search(res.get("reason") or ""))
        refused = pr_url_pattern(repo).match(res.get("pr_url") or "") if res.get("pr_accepted") is False else None
        if refused:
            result = f"the fixer named {link('PR #' + refused.group(1), res['pr_url'])}, {res.get('pr_rejected') or 'refused by the label step'}, so it was not verified"
        elif res.get("action_taken") == "pr":
            result = "the fixer reported a fix PR, but its link is not usable"
        elif other:
            result = f"{kind}, filed {other}" if res.get("action_taken") == "ticket" else f"already tracked in {other}"
        else:
            result = ("" if asks else to_md(fixed_by(res, repo)).strip()) or kind
        owner = (res.get("owner_team") or "").strip().upper()
        facts = [fact("Result", result)] + ([fact("Suggested owner", owner)] if TEAM_KEY.fullmatch(owner) else [])
    question = asked(res.get("reason")) if res.get("escalated") else ""
    parts = [("Not this ticket's failure", differs(res))] + found_parts(res, finding=not opened) + [("Open question", question)]
    return facts, [(title, text) for title, text in parts if text]


def named_fix(res, repo, ticket_id=None):
    """The change the fixer says already fixes the test, ("pr", number) or ("commit", sha) from its `fixed_by`, when
    it wrote no fix for that reason, asks for no person and links no issue but the one that asked; None otherwise.
    Its prose alone names no fix to close on, and a fix for another failure than the ticket's closes nothing."""
    m = ISSUE_ID.search(res.get("ticket_url") or "")
    other = bool(res.get("ticket_url")) and not (m and m.group(1) == ticket_id)
    if res.get("action_taken") != "none" or other or res.get("escalated") or REJECTED.search(res.get("reason") or "") or differs(res):
        return None
    return fixed_ref(res, repo)


def merged_fix(repo, ref):
    """The pull request behind what the fixer named, in the shape of ticket_group's merged fixes, once it is merged
    to the default branch: that pull request, or the one whose merge commit the named commit is. None when there is
    none or it could not be read."""
    kind, value = ref
    try:
        prs = [gh_api(f"repos/{repo}/pulls/{value}")] if kind == "pr" else gh_api(f"repos/{repo}/commits/{value}/pulls")
        for p in prs:
            base = p.get("base") or {}
            if kind == "commit" and not (p.get("merge_commit_sha") or "").startswith(value.lower()):
                continue
            if p.get("merged_at") and base.get("ref") == (base.get("repo") or {}).get("default_branch"):
                return {"number": p["number"], "url": p.get("html_url"), "title": p.get("title"), "merged_at": p["merged_at"]}
    except (subprocess.CalledProcessError, ValueError, KeyError, TypeError, AttributeError) as e:
        print(f"::warning::the fix the fixer named, {value}, could not be read, the ticket stays as it is: {e}", file=sys.stderr)
    return None


def found_fix(v, answers, repo, window):
    """The verdict to answer with. A test that still counted as failing is fixed after all when the fixer wrote no
    fix because a merged pull request already has it, and every nightly since that merge is a recorded pass: as
    many as a merged fix that names the ticket needs when the fixer verified its answer and left nothing in `unsure`,
    MIN_PASSES_ON_A_GUESS when it guessed or still names a doubt, since a test that fails one night in ten passes
    three in a row after any merge. The verdict
    then carries that pull request and the fixer's answer. A night that skipped the test or has no report keeps the
    ticket open. Otherwise `v`."""
    spec = v.get("spec") or {}
    if v["verdict"] != "active" or len(answers or []) != 1 or not window or not spec.get("history"):
        return v
    res = answers[0].get("result") or {}
    ref = named_fix(res, repo, (v.get("ticket") or {}).get("id"))
    pr = merged_fix(repo, ref) if ref else None
    sure = res.get("confidence") == "verified" and not doubt(res)
    passes = MIN_PASSES_SINCE_FIX if sure else MIN_PASSES_ON_A_GUESS
    fixed = fixed_verdict(spec, window, pr, "was found by the fixer", every=True, passes=passes) if pr else None
    return dict(v, **fixed, fixer=res) if fixed else v


def requester_of(comments, pr_number):
    """The mention of the person who asked, from the bot's report on the ticket that announced this PR, so the replies
    that follow tag the same person. "" when no report carries one."""
    for c in reversed(comments):
        body = (c.get("body") or "").strip()
        m = CC.search(body.splitlines()[-1]) if body.startswith("🤖") and f"[PR #{pr_number}](" in body else None
        if m:
            return m.group(1)
    return ""


def follow_up(mode, ticket_id, text, pr_number, token, dry_run, pr_body=""):
    """A verification reply posted on the ticket instead of the nightly's Slack thread, once per PR and kind. It mentions
    the person who asked: the one the PR is stamped with, which is there before any verification starts, or else the
    one the bot's first report on that PR mentioned."""
    body = to_md(text)
    what = "needs a person" if mode == "needs-person" else "is (?:verified|ready for review)"
    marker = re.compile(rf"PR #{pr_number}\]\([^)]*\) {what}")
    out = {"ticket": ticket_id, "body": body, "dry_run": dry_run, "posted": False}
    if dry_run:
        out["reason"] = f"the PR is for {ticket_id}, dry run, the reply below was not posted"
        return out
    issue = linear_query(token, COMMENTS_QUERY, {"id": ticket_id})["issue"]
    if any(marker.search(((c.get("body") or "").splitlines() or [""])[0]) for c in issue["comments"]["nodes"]):
        out["reason"] = f"{ticket_id} already carries this reply, nothing posted"
        return out
    who = mention(token, requester_in(pr_body)) or requester_of(issue["comments"]["nodes"], pr_number)
    if who:
        body = out["body"] = f"{body.rstrip()}\n\ncc {who}\n"
    res = linear_query(token, COMMENT, {"input": {"issueId": issue["id"], "body": body}})["commentCreate"]
    if not res.get("success"):
        raise RuntimeError(f"Linear refused the reply on {ticket_id}")
    out.update(posted=True, comment_url=(res.get("comment") or {}).get("url"), reason=f"the PR is for {ticket_id}, replied there instead of Slack")
    return out


def merged(pr, token, dry_run):
    """A merged fix PR that names a ticket on its first line: the ticket moves to Ready for Release and says why, once."""
    number, (ticket_id, _) = pr["number"], ticket_of(pr.get("body"))
    out = {"ticket": ticket_id, "verdict": "merged", "state": None, "body": "", "dry_run": dry_run, "moved_to": None, "comment_url": None}
    if not ((pr.get("head") or {}).get("ref") or "").startswith(BOT_BRANCH_PREFIX):
        out["reason"] = f"PR #{number} is not on a `{BOT_BRANCH_PREFIX}` branch, nothing to do"
    elif not ticket_id:
        out["reason"] = f"PR #{number} names no ticket, nothing to do"
    elif not pr.get("merged"):
        out["reason"] = f"PR #{number} was closed without a merge, {ticket_id} stays as it is"
    if out.get("reason"):
        return out
    state, issue, who = MERGED_STATE, None, ""
    if not dry_run:
        issue = linear_query(token, COMMENTS_QUERY, {"id": ticket_id})["issue"]
        if any(re.search(rf"PR #{number}\]\([^)]*\) is merged", c.get("body") or "") for c in issue["comments"]["nodes"]):
            out["reason"] = f"{ticket_id} already says PR #{number} is merged, nothing posted"
            return out
        if issue["state"]["type"] in CLOSED or issue["state"]["name"] == state:
            state = None
        who = mention(token, requester_in(pr.get("body"))) or requester_of(issue["comments"]["nodes"], number)
    body = f"✅ {link('PR #' + str(number), pr.get('html_url'))} is merged." + (f" Moved the ticket to {state}." if state else "") + (f" cc {who}" if who else "") + "\n"
    out.update(state=state, body=body)
    if issue:
        out.update(apply(token, {"id": ticket_id, "uuid": issue["id"]}, body, state))
    return out


def day(ts):
    return (ts or "")[:10]


def link(text, url):
    return f"[{text}]({url})" if url else text


def by_hand(repo, ticket):
    """How a person starts the check again: the manual run. Its answer mentions whoever the last report was for."""
    return BY_HAND.format(repo=repo, ticket=ticket.get("id"))


def last_asked(token, ticket_id):
    """The mention of the person the bot's newest report on the ticket was for, so that a run started by hand, which
    carries no requester, still tags who asked. "" when no report carries one or the ticket cannot be read."""
    if not (token and ticket_id):
        return ""
    try:
        comments = linear_query(token, COMMENTS_QUERY, {"id": ticket_id})["issue"]["comments"]["nodes"]
    except (OSError, RuntimeError, ValueError, KeyError, TypeError) as e:
        print(f"::warning::the earlier reports on {ticket_id} could not be read, the answer has no mention: {e}", file=sys.stderr)
        return ""
    for c in reversed(comments):
        body = (c.get("body") or "").strip()
        m = CC.search(body.splitlines()[-1]) if body.startswith("🤖") else None
        if m:
            return m.group(1)
    return ""


def ran_all(v, spec):
    """True when the run checked all the tests a ticket fits, not one."""
    return (not spec.get("full_name") and len(v.get("matches") or []) > 1
            and v["verdict"] in ("outdated", "active", "quiet")
            and not (v.get("evidence") or {}).get("lane_exclusions"))


def red_runs(ev):
    """The evidence runs in which a test failed: a run counts once, however many of its tests failed."""
    return sum(1 for r in ev.get("runs") or [] if any(st in FAIL_STATES for st in (r.get("specs") or {}).values()))


def outcome(v, spec, tag, unread=False, again=""):
    """(headline, labeled lines, titled paragraphs, what to do next) for a verdict the fixer did not answer."""
    verdict, ev, fix = v["verdict"], v.get("evidence") or {}, v.get("attempted_fix")
    sha = f"`{(ev.get('head_sha') or '')[:8]}`"
    earlier = f"{link('PR #' + str(fix['number']), fix.get('url'))}, merged {day(fix.get('merged_at'))}" if fix else ""
    if verdict == "outdated":
        runs = len(ev.get("runs") or [])
        facts = [fact("Fresh runs", f"{runs} of {runs} green on main at {sha}, {ev.get('passes_per_run')} passes each")]
        return "The tests pass again." if ran_all(v, spec) else "The test passes again.", facts + ([fact("Earlier fix", earlier)] if fix else []), [], COMES_BACK.format(again=again)
    if verdict == "gone":
        seen = spec.get("last_ran") or {}
        facts = [fact("Why", v["reason"])] + ([fact("Last seen", link("nightly of " + day(seen.get("created_at")), seen.get("url")))] if seen else [])
        return "The test is no longer in the nightly.", facts, [], f"If it lives on under a new name, add a `Spec:` line with the new name, then {again}."
    if verdict == "fixed":
        pr, res = v["pr"], v.get("fixer")
        facts = [fact("Fix", f"{link('PR #' + str(pr['number']), pr.get('url'))}, merged {day(pr.get('merged_at'))}" + (f", released in `{tag}`" if tag else "")),
                 fact("Since the fix", f"passed {pr.get('passed_since')} nightlies, no failure")]
        closing = UNREAD.format(again=again) if unread else COMES_BACK.format(again=again) if res else "No action needed."
        return "This is already fixed.", facts, found_parts(res) if res else [], closing
    if verdict == "in-flight":
        pr = v["pr"]
        facts = [fact("PR", " ".join(x for x in (link("PR #" + str(pr["number"]), pr.get("url")), pr.get("title") or "") if x))]
        return "A fix is already open for this test.", facts + ([fact("PR status", pr["status"])] if pr.get("status") else []), [], PR_OPEN.format(again=again)
    if verdict == "active":
        if not spec.get("fails_in_window"):
            facts = [fact("Fresh runs", f"{red_runs(ev)} of {len(ev.get('runs') or [])} red on main at {sha}")]
        else:
            facts = [fact("Reruns", f"at {sha}: {ev['hint']}")] if ev.get("hint") not in (None, "not-needed", "unavailable") else []
        if ran_all(v, spec):
            failed = sorted({name for r in ev.get("runs") or [] for name, st in (r.get("specs") or {}).items() if st in FAIL_STATES})
            facts += [fact("Failed", ", ".join(f"`{name}`" for name in failed))] if failed else []
        if ev.get("lane_exclusions"):
            facts.append(fact("Not rerun", ev.get("reason", "")))
        return "The test still fails. Needs a person, see the run.", facts + ([fact("Earlier fix", f"{earlier}, did not hold")] if fix else []), [], ""
    if verdict == "quiet":
        if ev.get("reason_code") == "lane_excluded" and not ev.get("runs"):
            return "Not rerun: the rerun workflow cannot host this lane.", [fact("Why", ev.get("reason", ""))], [], ""
        if ev.get("lane_exclusions"):
            return "The rerun evidence is incomplete, so I could not tell whether the test still fails.", [fact("Not rerun", ev.get("reason", ""))], [], ""
        return "The reruns did not finish, so I could not tell whether the test still fails. See the run.", [], [], ""
    if verdict == "not-running":
        newest = next((s for s in spec.get("history") or [] if s not in RAN), "")
        seen = spec.get("last_ran") or {}
        why = f"the {link('nightly of ' + day(seen.get('created_at')), seen.get('url'))} reports it {NOT_RUNNING.get(newest, newest)}"
        return "The nightly does not run this test, so I cannot check it. Needs a person.", [fact("Why", why)], [], ""
    if verdict == "ambiguous":
        matches = v.get("matches") or []
        listed = [f"- `{m}`" for m in matches[:MAX_MATCHES]] + ([f"- and {len(matches) - MAX_MATCHES} more"] if len(matches) > MAX_MATCHES else [])
        why = (f"My guess is `{v['pick_guess']}`. " if v.get("pick_guess") else "") + (v.get("pick_reason") or "")
        return f"I could not tell which test this ticket is about. {len(matches)} tests match:", listed, [], f"{why} {SPEC_LINE.format(again=again)}".strip()
    if verdict == "not-found":
        return "I could not match this ticket to a test in the nightly reports.", [], [], SPEC_LINE.format(again=again)
    if verdict == "failed-run":
        return "The run failed before I could decide. Needs a person, see the run.", [], [], ""
    if verdict == "not-covered":
        return "This ticket is about another repository's test. I only cover the nightly of the repository I run in.", [], [], ""
    return f"{verdict}: {v.get('reason', '')}.", [], [], ""


def answer(v, who, run_url, repo, answers=None, in_progress=False):
    """(comment body, state to move to or None). The comment: a headline that says what happened, one labeled line per
    short fact, one titled paragraph per longer text, the next step, and below a rule the run and the requester in cc.
    `answers` are the fixer's, one per group, when it ran on an active spec. `in_progress` says the run moved the
    ticket to In Progress; without a fix PR it goes back to the state it had, which is then the state returned."""
    verdict, spec, ticket = v["verdict"], v.get("spec") or {}, v.get("ticket") or {}
    current = ticket.get("state") or {}
    state = {"outdated": "Canceled", "gone": "Canceled"}.get(verdict)
    tag, unread = "", False
    if verdict == "fixed":
        out, tag = released(repo, v["pr"])
        state, tag, unread = (RELEASED_STATE, tag, False) if out else (MERGED_STATE, "", out is None)
    fixer_answered = verdict == "active" and bool(answers)
    pending = fixer_answered and any(fix_pr(a.get("result") or {}, repo) for a in answers)
    if pending:
        state = "In Review"
    if state and stays(current, state):
        state = None
    back = bool(in_progress) and verdict in ("active", "failed-run") and not pending and current.get("type") in NOT_STARTED
    if back:
        state = current["name"]
    if fixer_answered:
        facts, parts, several = [], [], len(answers) > 1
        for a in answers:
            label = a.get("label") or "unlabeled"
            own_facts, own_parts = fixer_report(a, ticket.get("id"), repo)
            facts += ([fact("Group", label)] if several else []) + own_facts
            parts += [(f"{title} ({label})" if several else title, text) for title, text in own_parts]
        headline, closing = (FIX_OPENED, REPLY_HERE) if pending else (NOTHING_FIXED, "")
    else:
        headline, facts, parts, closing = outcome(v, spec, tag, unread, by_hand(repo, ticket))
    head = [fact("Test", f"`{spec['full_name']}`")] if spec.get("full_name") else []
    if spec.get("history"):
        nights, last = len(spec["history"]), spec.get("last_failed") or {}
        head.append(fact("Nightlies", f"failed {spec['fails_in_window']} of the last {nights}, last on {link(day(last.get('created_at')), last.get('url'))}"
                                      if spec.get("fails_in_window") else f"no failure in the last {nights}"))
    moved = [fact("Ticket", f"moved back to {state}" if back else f"moved to {state}")] if state else []
    if spec.get("picked"):
        parts = parts + [("Why this test", f"The ticket fits {spec['picked']['from']} tests, I picked this one. {spec['picked']['reason']}")]
    if ran_all(v, spec):
        matches = v["matches"]
        head = [fact("Tests", f"the ticket fits {len(matches)} tests and none failed in the nightlies, so I ran all of them")]
        parts = [("Tests run", ", ".join(f"`{m}`" for m in matches))] + parts
    if closing:
        parts = parts + [("Next step", closing)]
    listed = head + facts + moved
    blocks = [TITLE, f"**{headline}**"] + (["\n".join(listed)] if listed else []) + [part(title, text) for title, text in parts]
    footer = " · ".join(x for x in (link("Autopilot run", run_url), f"cc {who}" if who else "") if x)
    return "\n\n".join(blocks) + "\n\n---\n" + footer + "\n", state


def stays(now, state):
    """A ticket that is already there, or closed, keeps its state. One closed state moves on: Ready for Release
    becomes Released once the fix is in a release, Linear counts both as completed."""
    onward = state == RELEASED_STATE and now.get("name") == MERGED_STATE
    return now.get("name") == state or (now.get("type") in CLOSED and not onward)


def move(token, ticket, state, only_from=None, only_types=None):
    """Move the ticket and return the state, or None when it stays: it is closed or already there, or it left the
    state (`only_from`) or the kind of state (`only_types`) this move starts from, so a person's change wins."""
    issue = linear_query(token, STATES_QUERY, {"id": ticket["uuid"]})["issue"]
    now = issue["state"]
    if stays(now, state) or (only_from and now["name"] != only_from) or (only_types and now["type"] not in only_types):
        print(f"::notice::{ticket['id']} is {now['name']}, its state stays", file=sys.stderr)
        return None
    target = next((s for s in issue["team"]["states"]["nodes"] if s["name"] == state), None)
    if not target:
        raise RuntimeError(f"the team of {ticket['id']} has no state named {state}")
    if not linear_query(token, MOVE, {"id": ticket["uuid"], "input": {"stateId": target["id"]}})["issueUpdate"]["success"]:
        raise RuntimeError(f"Linear refused to move {ticket['id']} to {state}")
    return state


def started(ticket, token, dry_run):
    """The fixer is about to work on a test that still fails: a ticket nobody started moves to In Progress. No
    comment, the run link is on the ticket already."""
    now = ticket.get("state") or {}
    out = {"ticket": ticket.get("id"), "state": None, "dry_run": dry_run, "moved_to": None}
    if now.get("type") not in NOT_STARTED:
        out["reason"] = f"{ticket.get('id')} is {now.get('name') or 'in an unknown state'}, its state stays"
        return out
    out["state"] = STARTED_STATE
    if not dry_run:
        out["moved_to"] = move(token, ticket, STARTED_STATE, only_types=NOT_STARTED)
    return out


def apply(token, ticket, body, state, only_from=None):
    """Move first, then comment, so the comment never claims a move that did not happen."""
    moved = move(token, ticket, state, only_from=only_from) if state else None
    res = linear_query(token, COMMENT, {"input": {"issueId": ticket["uuid"], "body": body}})["commentCreate"]
    if not res.get("success"):
        raise RuntimeError(f"Linear refused the comment on {ticket['id']}")
    return {"moved_to": moved, "comment_url": (res.get("comment") or {}).get("url")}


def write_summary(path, result):
    head = f"### Answer on {result['ticket']}" + (" (dry run, nothing written)" if result["dry_run"] else "")
    lines = ["", head, "", f"- Verdict: **{result['verdict']}**", f"- State: {result['state'] or 'unchanged'}"]
    if result.get("comment_url"):
        lines.append(f"- Comment: {result['comment_url']}")
    lines += [""] + ["> " + line if line else ">" for line in result["body"].rstrip("\n").split("\n")]
    with open(path, "a") as f:
        f.write("\n".join(lines) + "\n")


def failed_run(ticket_path):
    """The verdict when the run failed before writing one: the ticket hears of it and goes back to where it was."""
    data = {}
    if ticket_path and os.path.isfile(ticket_path):
        with open(ticket_path) as f:
            data = json.load(f)
    return {"verdict": "failed-run", "reason": "the run failed before a verdict", "ticket": data.get("ticket") or {}, "spec": data.get("spec") or {}, "evidence": None}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="loft-sh/loft-enterprise")
    ap.add_argument("--verdict", help="verdict.json from ticket_verdict.py")
    ap.add_argument("--merged-pr", type=int, help="instead of a verdict: a closed fix PR, its ticket moves when it was merged")
    ap.add_argument("--start", help="instead of a verdict: ticket.json of a ticket the fixer starts on, it moves to In Progress")
    ap.add_argument("--in-progress", default="false", help="'true' when --start moved the ticket earlier in this run")
    ap.add_argument("--run-url", default="")
    ap.add_argument("--groups", help="groups.json of the select step, for the fixer's answers")
    ap.add_argument("--answers-dir", help="the directory holding one agent-result.json per group")
    ap.add_argument("--ticket", help="ticket.json of the select step, for the nightlies a fix the fixer found is checked against")
    ap.add_argument("--dry-run", action="store_true", help="render the answer, write nothing to Linear")
    ap.add_argument("--out", required=True)
    ap.add_argument("--github-output")
    ap.add_argument("--summary")
    args = ap.parse_args()
    if args.merged_pr:
        pr = gh_api(f"repos/{args.repo}/pulls/{args.merged_pr}")
        token = linear_token(os.environ) if not args.dry_run and pr.get("merged") and ticket_of(pr.get("body"))[0] else ""
        dry_run = args.dry_run or not token
        result = merged(pr, token, dry_run)
        with open(args.out, "w") as f:
            json.dump(result, f, indent=2)
        if args.github_output:
            write_output(args.github_output, "state", result["moved_to"] or "")
        if args.summary and result["body"]:
            write_summary(args.summary, result)
        print(result.get("reason") or f"{'rendered' if dry_run else 'posted'} the merge note on {result['ticket']}, state {result['state'] or 'unchanged'}", file=sys.stderr)
        if dry_run and result["body"]:
            print(result["body"])
        return
    token = linear_token(os.environ)
    dry_run = args.dry_run or not token
    if args.start:
        with open(args.start) as f:
            result = started(json.load(f).get("ticket") or {}, token, dry_run)
        with open(args.out, "w") as f:
            json.dump(result, f, indent=2)
        going = result["state"] == STARTED_STATE and (dry_run or result["moved_to"] == STARTED_STATE)
        line = result.get("reason") or f"{result['ticket']} {'would move' if dry_run else 'moved' if going else 'did not move'} to {STARTED_STATE}"
        if args.github_output:
            write_output(args.github_output, "in-progress", "true" if going else "false")
        if args.summary:
            with open(args.summary, "a") as f:
                f.write(f"\nTicket state: {line}\n")
        print(line, file=sys.stderr)
        return
    if not args.verdict:
        ap.error("one of --verdict, --merged-pr and --start is required")
    if os.path.isfile(args.verdict):
        with open(args.verdict) as f:
            v = json.load(f)
    else:
        v = failed_run(args.ticket)
    ticket = v.get("ticket") or {}
    answers = None
    if args.groups and args.answers_dir and os.path.isfile(args.groups):
        with open(args.groups) as f:
            answers = load_answers(json.load(f).get("selected") or [], args.answers_dir)
    if args.ticket and os.path.isfile(args.ticket):
        with open(args.ticket) as f:
            v = found_fix(v, answers, args.repo, json.load(f).get("window"))
    who = mention(token, ticket.get("requester")) or last_asked(token, ticket.get("id"))
    body, state = answer(v, who, args.run_url, args.repo, answers, args.in_progress == "true")
    result = {"ticket": ticket.get("id"), "verdict": v["verdict"], "state": state, "body": body, "dry_run": dry_run, "moved_to": None, "comment_url": None}
    if not dry_run:
        back = state is not None and state == (ticket.get("state") or {}).get("name")
        result.update(apply(token, ticket, body, state, only_from=STARTED_STATE if back else None))
    with open(args.out, "w") as f:
        json.dump(result, f, indent=2)
    if args.github_output:
        write_output(args.github_output, "state", result["moved_to"] or "")
    if args.summary:
        write_summary(args.summary, result)
    print(f"{'rendered' if dry_run else 'posted'} the answer on {result['ticket']}: {v['verdict']}, state {state or 'unchanged'}", file=sys.stderr)
    if dry_run:
        print(body)


if __name__ == "__main__":
    main()
