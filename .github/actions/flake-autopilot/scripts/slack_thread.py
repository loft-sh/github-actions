#!/usr/bin/env python3
"""Replies in the nightly's #ci-tests-alerts thread (ENGQA-2061): the run report once every fixer has answered, the
hand-over once a bot PR is ready, the needs-a-person note when a PR stays a draft, and the stop note when the run
looked at no spec. The alert is a webhook post, so the workflow never learns its thread id: the script lists the
channel's messages from the nightly's start and takes the one that carries the nightly's run URL. Without a bot token
it does nothing, and a missing alert is reported, never an error: the hand-over on GitHub already happened.
"""
import argparse
import glob
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

from agent_result import TICKET_URL, pr_url_pattern, unsure_of
from collect_nightly import FAIL_STATES
from release_line import ReleaseLine
from rerun_specs import gh_api

CHANNEL = "C08JT9DPFNF"  # #ci-tests-alerts
NIGHTLY_LINK = re.compile(r"nightly run \[(\d+)\]\((https://[^\s)]+/actions/runs/\1)\)")
RUN_LINK = re.compile(r"https://github\.com/[^\s/]+/[^\s/]+/actions/runs/(\d+)")
ISSUE_ID = re.compile(r"/issue/([A-Z]+-\d+)")
MAX_DOUBT_CHARS = 300
SENTENCE_END = re.compile(r"[.!?](?= )")
UNRELATED = re.compile(r"\b(?:unrelated|not related|no relation|(?:a different|another|an other|the other) (?:failure|cause|error|symptom)|"
                       r"does(?: not|n't) (?:cover|fix|address|explain) (?:this|the current))", re.I)
PR_NUMBER = re.compile(r"/pull/(\d+)")
TICKET_LINE = re.compile(r"Opened by the flake fixer bot for \[([A-Z][A-Z0-9]*-\d+)\]\((https://linear\.app/[^\s)]+)\)")
CLAUSE = re.compile(r"[,;:]| (?:even though|although|because|so that|so|but|and|while|which) ")
HANDLED_BY = re.compile(r"(?:pull request|PR) #(\d+)|commit ([0-9a-f]{7,40})\b", re.I)
REJECTED = re.compile(r"fix rejected|did not answer|objected", re.I)
CAUSE_BEFORE = re.compile(r"\b(?:introduced|caused|broke|broken|regression|regressed|since|after)\s+(?:by|in|from|with|of)?\s*$", re.I)
CAUSE_AFTER = re.compile(r"^\s*(?:\([^)]*\)\s*)?(?:broke|breaks|introduced|caused|causes|regressed)\b", re.I)
FIX_BEFORE = re.compile(r"\b(?:fix(?:ed|es)?|restored|covered|handled|resolved|addressed)\s+(?:is\s+)?(?:pending\s+|open\s+|landed\s+|merged\s+)?(?:by|in|with|as)\s*$", re.I)
NEGATED = re.compile(r"\b(?:not|never|no longer|isn't|hasn't|wasn't)\s+(?:yet\s+|been\s+)?(?:fix|restor|cover|handl|resolv|address)\w*\s+(?:by|in|with|as)\s*$", re.I)
FIX_AFTER = re.compile(r"^\s*(?:\([^)]*\)\s*)?(?:on\s+main\s+)?(?:already\s+|now\s+|also\s+)?(?:fix(?:es|ed)?|restores?|restored|covers?|covered|handles?|handled|resolves?|resolved|addresses|addressed)\b", re.I)
API = os.environ.get("SLACK_API_URL") or "https://slack.com/api/"
PAGES = 5
PAGE_SIZE = 200
TRIES = 3
WAITS = (1, 2)
RETRY_AFTER_CAP = 30


def nightly_run(body):
    """The nightly run's id and URL from the first line the bot writes in its PR body, else the first run link."""
    m = NIGHTLY_LINK.search(body or "")
    if m:
        return m.group(1), m.group(2)
    m = RUN_LINK.search(body or "")
    if m:
        return m.group(1), m.group(0)
    return None, None


STATUS_BLOCK = re.compile(r"\A\s*<!-- flake-autopilot-status -->.*?<!-- /flake-autopilot-status -->", re.S)


def ticket_of(body):
    """The Linear ticket a ticket run's PR names on its first line, (id, url), else (None, None). The verification
    puts its status block on top of the body; the first line is the one below it."""
    m = TICKET_LINE.match((STATUS_BLOCK.sub("", body or "").strip().splitlines() or [""])[0])
    return (m.group(1), m.group(2)) if m else (None, None)


def http(url, data, headers):
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.loads(resp.read().decode())


def retry_after(err):
    """The seconds a 429 asks for, capped, or the next fixed wait."""
    try:
        return min(max(float(err.headers.get("Retry-After")), 0), RETRY_AFTER_CAP)
    except (AttributeError, TypeError, ValueError):
        return None


def slack(token, method, payload, send=http):
    """One Slack Web API call, retried twice on a rate limit or a server error. The token travels only in the header;
    any other failure, including an `ok: false` answer, is an error."""
    data = urllib.parse.urlencode(payload).encode()
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/x-www-form-urlencoded"}
    for attempt in range(TRIES):
        last = attempt == TRIES - 1
        try:
            answer = send(API + method, data, headers)
        except urllib.error.HTTPError as e:
            if last or (e.code != 429 and e.code < 500):
                raise RuntimeError(f"{method} failed: HTTP {e.code}") from None
            time.sleep(retry_after(e) or WAITS[attempt])
            continue
        if answer.get("ok"):
            return answer
        if answer.get("error") == "ratelimited" and not last:
            time.sleep(WAITS[attempt])
            continue
        raise RuntimeError(f"{method} failed: {answer.get('error', 'no error given')}")


def find_alert(token, channel, run_url, oldest, send=http):
    """The ts of the oldest webhook post since `oldest` that carries the nightly's run URL: the failure alert itself.
    A re-run posts the same URL again, green or red, and a person may paste it; both are newer and both are skipped."""
    wanted = re.compile(re.escape(run_url) + r"(?!\d)")
    cursor, found = "", None
    for _ in range(PAGES):
        payload = {"channel": channel, "limit": PAGE_SIZE, "oldest": f"{oldest:.6f}"}
        if cursor:
            payload["cursor"] = cursor
        page = slack(token, "conversations.history", payload, send)
        for msg in page.get("messages", []):
            is_webhook = msg.get("bot_id") or msg.get("subtype") == "bot_message"
            if is_webhook and wanted.search(json.dumps(msg)):
                found = msg["ts"]  # newest first, so the last match is the first alert
        cursor = (page.get("response_metadata") or {}).get("next_cursor") or ""
        if not page.get("has_more") or not cursor:
            break
    return found


def thread_messages(token, channel, thread, send=http, parent=False):
    """The replies in the alert's thread, the alert itself left out unless `parent` asks for it."""
    page = slack(token, "conversations.replies", {"channel": channel, "ts": thread, "limit": PAGE_SIZE}, send)
    return page.get("messages", [])[0 if parent else 1:]


def header(m):
    """A reply's first line. A follow-up says there what became of its PR; the lines below may quote the fixer."""
    return ((m.get("text") or "").splitlines() or [""])[0]


def already_replied(token, channel, thread, marker, send=http, messages=None, headers=False):
    """True when a reply in the thread already matches `marker` (a hand-over phrase, a report heading, as a regular
    expression), so a re-run of the step posts nothing twice. With `headers` only a reply's first line counts."""
    wanted = re.compile(marker)
    messages = thread_messages(token, channel, thread, send) if messages is None else messages
    return any(wanted.search(header(m) if headers else json.dumps(m)) for m in messages)


PR_STATE = re.compile(r"PR #(\d+)>? (is verified|is ready for review|needs a person)")


def handover_marker(pr):
    return rf"PR #{pr}>? is (verified|ready for review)"


def needs_person_marker(pr):
    return rf"PR #{pr}>? needs a person"


def report_marker(run_id):
    return rf"(Flake fixer report[^\n]*nightly run {run_id}|report for nightly run {run_id})(?!\d)"


def stop_marker(run_id):
    return rf"skipped (<[^|>]+\|)?nightly run {run_id}(?!\d)"


def pr_states(messages):
    """What the thread already says about each bot PR: `verified` or `needs-person`, from the first line of the bot's own
    replies, the generated header. A person's message that mentions a PR's state is a question, not a hand-over."""
    states = {}
    for m in messages:
        if not (m.get("bot_id") or m.get("subtype") == "bot_message"):
            continue
        for number, what in PR_STATE.findall(header(m)):
            states[number] = "needs-person" if what == "needs a person" else "verified"
    return states


def tag(group):
    return f"<!subteam^{group}>" if group else "@qa-team"


def slack_escape(text):
    """Slack reads `<...>` as a link or a mention and `&` as an entity; agent and log text must not."""
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def link(url, text):
    """A Slack link that shows `text`, or the text alone without a URL."""
    return f"<{url}|{slack_escape(text)}>" if url else slack_escape(text)


def question_of(text, limit=160):
    """The sentence of the fixer's reason that asks something: the first that ends with a question mark, else the
    first that weighs a `whether`, `should` or `can`, else the first sentence."""
    parts = [p.strip() for p in re.split(r"(?<=[.?])\s+|\n+", (text or "").strip()) if p.strip()]
    asked = next((p for p in parts if p.endswith("?")), None) or next((p for p in parts if re.search(r"\b(?:whether|should|can|could)\b", p, re.I)), None)
    return short_fact(asked or text, limit)


def asked(text, limit=160):
    """The first sentence of the fixer's reason that ends in a question mark; '' when it asks nothing."""
    parts = [p.strip() for p in re.split(r"(?<=[.?])\s+|\n+", (text or "").strip())]
    question = next((p for p in parts if p.endswith("?")), "")
    return short_fact(question, limit) if question else ""


def short_fact(text, limit=160):
    """The first sentence; one that runs past `limit` is cut at its last clause break, so a line never stops mid-thought."""
    fact = re.split(r"(?<=[.?])\s+|\n+", (text or "").strip())[0].rstrip(".")
    if len(fact) <= limit:
        return fact
    clause = [m.start() for m in CLAUSE.finditer(fact[:limit + 1])]
    spaces = [i for i, c in enumerate(fact[:limit + 1]) if c == " "]
    at = [c for c in clause if c >= limit // 2] or [s for s in spaces if s >= limit // 2] or clause or spaces or [limit]
    return fact[:at[-1]].rstrip(" ,;:") + "…"


def sentence(fact):
    return fact if fact.endswith(("…", "?")) else fact + "."


def whole_sentences(text, limit):
    """The text on one line, whole sentences only: past `limit` it ends with the last sentence that fits."""
    text = " ".join(text.split()) if isinstance(text, str) else ""
    if len(text) <= limit:
        return text if text[-1:] in ("", ".", "!", "?", "…") else text + "."
    ends = [m.end() for m in SENTENCE_END.finditer(text[:limit + 1])]
    return text[:ends[-1]] if ends else sentence(short_fact(text, limit))


def doubt(a, limit=MAX_DOUBT_CHARS):
    """What the fixer is not sure about, in its own one or two sentences; empty when it is sure."""
    return whole_sentences(unsure_of(a), limit)


def said(a, limit=MAX_DOUBT_CHARS):
    """The fixer's own words for a person: what it is not sure about, else its reason."""
    return doubt(a, limit) or whole_sentences(a.get("reason"), limit)


def fixed_ref(a, repo):
    """The fixer's `fixed_by` as ("pr", number) or ("commit", sha) of this repo; None when it is neither."""
    ref = (a.get("fixed_by") or "").strip() if repo else ""
    m = re.fullmatch(rf"(?:https://github\.com/{re.escape(repo)}/pull/|(?:PR\s*)?#?)(\d+)(?:/\S*)?", ref, re.I) if ref else None
    if m:
        return "pr", m.group(1)
    c = re.fullmatch(rf"(?:https://github\.com/{re.escape(repo)}/commit/)?([0-9a-f]{{7,40}})", ref, re.I) if ref else None
    return ("commit", c.group(1)) if c else None


def fix_phrase(ref, repo):
    """A pull request may still be open, so it is 'pending'; a commit is on main, so 'fixed'. '' without a reference."""
    kind, value = ref or ("", "")
    if kind == "pr":
        return "a fix is pending in " + link(f"https://github.com/{repo}/pull/{value}", f"PR #{value}")
    if kind == "commit":
        return "already fixed by " + link(f"https://github.com/{repo}/commit/{value}", f"commit {value[:10]}")
    return ""


def named_fix(a, repo):
    """What already covers the cause, as ("pr", number) or ("commit", sha): the fixer's `fixed_by` when it is one of
    this repo's pull requests or commits, otherwise what its reason names, see handled_ref. None when neither does."""
    return fixed_ref(a, repo) or handled_ref(a.get("reason"), repo)


def fixed_by(a, repo):
    return fix_phrase(named_fix(a, repo), repo)


def handled_ref(reason, repo, skip_unrelated=True):
    """What the fixer's prose says already covers the cause (its rule 1), when `fixed_by` is empty: the first pull
    request or commit that a fixing phrase points at ("fixed by X", "an open fix in X", "X restores it") and no cause
    phrase does ("regression in X", "introduced by X", "X broke"), in a sentence that does not call it unrelated
    ("X fixed a merge conflict, which is unrelated to this timeout") unless `skip_unrelated` is False; None when there
    is none."""
    text = reason or ""
    for m in HANDLED_BY.finditer(text) if repo else []:
        before, after = text[max(0, m.start() - 60):m.start()], text[m.end():m.end() + 60]
        if CAUSE_BEFORE.search(before) or CAUSE_AFTER.match(after) or NEGATED.search(before):
            continue
        starts = [e.end() for e in SENTENCE_END.finditer(text, 0, m.start())]
        end = SENTENCE_END.search(text, m.end())
        if skip_unrelated and UNRELATED.search(text[starts[-1] if starts else 0:end.end() if end else len(text)]):
            continue
        if FIX_BEFORE.search(before) or FIX_AFTER.match(after):
            return ("pr", m.group(1)) if m.group(1) else ("commit", m.group(2))
    return None


def handled_by(reason, repo):
    return fix_phrase(handled_ref(reason, repo), repo)


TEAM_KEY = re.compile(r"\b([A-Z][A-Z0-9]{1,9})\b(?!-\d)")


def team_tags(teams, *keys):
    """The Slack groups of these team keys as tags, each once and in the order given; "" when none has a group."""
    groups = list(dict.fromkeys(teams[k] for k in keys if k in teams))
    return " ".join(f"<!subteam^{g}>" for g in groups)


def asked_teams(reason, teams):
    """The teams the fixer's questions name by key, `ENGCP` in `Question for Control Plane (ENGCP): ...?`, from every
    sentence of its reason that ends in a question mark. A key that is part of an issue id, `ENGCP-2119`, names an
    issue, not a team that is asked."""
    parts = [p.strip() for p in re.split(r"(?<=[.?])\s+|\n+", (reason or "").strip())]
    return [k for p in parts if p.endswith("?") for k in TEAM_KEY.findall(p) if k in teams]


def label_of(label_filter):
    """The short group name from its label or filter: `feature: containsAny kubectl-shell` and `feature:kubectl-shell`
    are both `kubectl-shell`, so one group has one name in the thread."""
    return slack_escape(re.split(r"[\s:]+", label_filter.strip())[-1]) if (label_filter or "").strip() else "the group"


def team_groups(spec):
    """`ENGPLAT=S01,ENGCP=S02` from the repository variable into a dict."""
    out = {}
    for item in (spec or "").split(","):
        if "=" in item:
            key, value = item.split("=", 1)
            out[key.strip().upper()] = value.strip()
    return out


def handover_text(label_filter, pr_url, runs, group, late=(), marked_ready=True, unread=False, asked="", unrelated=()):
    """`late` names the checks that started with the ready flip and did not end green, `unread` says they could not be
    read at all; `marked_ready` False means the bot could not take the PR out of draft; `unrelated` are the runs that
    failed on specs outside the fix in both attempts, each `{"n", "specs"}`."""
    pr = link(pr_url, f"PR #{PR_NUMBER.search(pr_url).group(1)}")
    head = f"✅ *{label_of(label_filter)}* · {pr} is ready for review" if marked_ready else f"🙋 *{label_of(label_filter)}* · {pr} is verified but still a draft"
    if unrelated:
        lines = [f"• The fixed spec passed in all {runs} feature runs" if runs else "• The fixed spec passed in every feature run"]
    else:
        lines = [f"• {runs} feature runs green" if runs else "• Feature runs green"]
    if not late and not unread:
        lines.append("• PR checks green")
    for u in unrelated:
        names = lambda specs: ", ".join(f"`{slack_escape(n)}`" for n in specs[:3])  # noqa: E731
        first = u.get("first_specs") or []
        if first and set(first) != set(u["specs"]):
            lines.append(f"• ⚠️ Run {u['n']} failed on {names(first)}, then on {names(u['specs'])}, all outside this fix; the fixed spec passed in every run")
        else:
            lines.append(f"• ⚠️ Run {u['n']} failed on a spec outside this fix: {names(u['specs'])}, the fixed spec passed in every run")
    if unread:
        lines.append("• ⚠️ The checks after the ready flip could not be read, please look")
    if late:
        lines.append(f"• ⚠️ {slack_escape(', '.join(late))} did not end green after the ready flip, please look")
    if not marked_ready:
        lines.append("• The bot could not mark it ready, a person has to")
    if asked:
        lines.append(f"• Review requested from {slack_escape(asked)}")
    return "\n".join([head, "", *lines, "", tag(group)])


def needs_person_text(label_filter, pr_url, why, group, nxt="", comment_url=""):
    """`why` is a list of short plain lines from the verification; `nxt` what a person can do."""
    pr = link(pr_url, f"PR #{PR_NUMBER.search(pr_url).group(1)}")
    lines = [f"• {slack_escape(w).rstrip('.')}" for w in (why if isinstance(why, (list, tuple)) else [why]) if w]
    where = link(comment_url or pr_url, "PR comment")
    tail = f"Next: {slack_escape(nxt).rstrip('.')}. Details in the {where}." if nxt else f"Details in the {where}."
    return "\n".join([f"🙋 *{label_of(label_filter)}* · {pr} needs a person", "", *lines, "", tail, tag(group)])


def load_verify(path):
    if path and os.path.isfile(path):
        with open(path) as f:
            return json.load(f)
    return {}


def followup_text(mode, label, pr_url, verify, group):
    """The hand-over or the needs-a-person reply for a verified round, wherever it is posted."""
    if mode == "handover":
        late = verify.get("checks_after_ready") or {}
        return handover_text(label, pr_url, len(verify.get("runs") or []), group,
                             [c["name"] for c in (late.get("red") or []) + (late.get("pending") or [])],
                             marked_ready=bool(verify.get("marked_ready", True)), unread=bool(late.get("unread")),
                             asked=verify.get("review_requested") or "", unrelated=verify.get("unrelated") or [])
    why = verify.get("person_why") or [verify.get("person_reason") or verify.get("reason") or "see the PR comment"]
    return needs_person_text(label, pr_url, why, group, verify.get("person_next") or "", verify.get("comment_url") or "")


def stopped_text(run_id, reason, run_url, nightly_url="", rel=None, with_link=True):
    return f"⏭️ *Flake fixer* skipped {run_name(run_id, nightly_url, rel)}: {slack_escape(reason)}." + (f" {link(run_url, 'Autopilot run')}" if with_link else "")


def day(iso):
    """`Nov 13` from an ISO timestamp, '' without one."""
    try:
        d = datetime.strptime((iso or "")[:10], "%Y-%m-%d")
    except ValueError:
        return ""
    return f"{d:%b} {d.day}"


def recurrence(group):
    """`failed 3 of the last 14 nights`, from the group's spec that failed most; '' when the group has no history."""
    best = (0, 0)
    for s in (group or {}).get("specs") or []:
        if not isinstance(s, dict):
            continue
        fails, nights = s.get("fails_in_window") or 0, len(s.get("history") or [])
        best = max(best, (fails, nights))
    fails, nights = best
    return f"failed {fails} of the last {nights} nights" if fails and nights else ""


def on_main(group):
    """How the group's spec that failed most did in main's nightlies before a release run, whose own slot is the
    first of its history; '' when the group has no history."""
    best = None
    for s in (group or {}).get("specs") or []:
        history = (s.get("history") or [])[1:] if isinstance(s, dict) else []
        mine = (sum(1 for st in history if st in FAIL_STATES), history.count("passed"), len(history))
        best = max(best, mine) if best else mine
    fails, passes, nights = best or (0, 0, 0)
    if fails:
        return f"failed {fails} of the last {nights} nights on main"
    if passes:
        return f"no failure in the last {nights} nights on main"
    return f"not in main's last {nights} nightlies" if nights else ""


def tracked(group, known):
    """What already exists for the group's specs, as (id, phrase): the ticket that tracks one of them and since when,
    else the bot's earlier PR for it that was declined or merged, else that the lookup failed. The lookup is the
    select step's known.json."""
    entries = []
    for s in (group or {}).get("specs") or []:
        if not isinstance(s, dict):
            continue
        k = ((known or {}).get("specs") or {}).get(s.get("full_name")) or {}
        entries.append((k, k.get("flags") or {}))
    for k, flags in entries:  # a ticket on any spec of the group comes before an earlier PR on another
        if flags.get("open_issue"):
            issue = next((i for i in k.get("issues") or [] if i.get("id") == flags["open_issue"]), {})
            since = day(issue.get("created_at"))
            return flags["open_issue"], link(issue.get("url"), flags["open_issue"]) + (f" open since {since}" if since else " is open")
    for _, flags in entries:
        if flags.get("declined_fix"):
            return "", f"an earlier fix, PR #{flags['declined_fix']}, was declined"
        if flags.get("merged_fix"):
            return "", f"an earlier fix, PR #{flags['merged_fix']}, was merged"
    return "", "the ticket lookup failed, check Linear by hand" if any(flags.get("linear_failed") for _, flags in entries) else ""


EARLIER_FIX = re.compile(r"an earlier fix, PR #(\d+), was merged")
EARLIER_STATE = {"in-run": " and is in this run's commit", "after-run": " and reached {branch} after this run's commit",
                 "backport-open": ", its backport to {branch} is still open", "needs-backport": " and is not in {branch}"}


def context_tail(group, known, line="", rel=None, nights=True):
    """What the reader should know next to the verdict. In a release run the bot's older merged fix for the spec is
    context only, with what the release branch has of it: it was matched by the spec's name, not by this failure.
    `nights` False leaves out how the spec did in the nightlies, which differs between specs that share a line."""
    issue, phrase = tracked(group, known)
    if issue and re.search(re.escape(issue) + r"(?!\d)", line):  # the verdict already links that ticket, not one it is a prefix of
        phrase = ""
    earlier = EARLIER_FIX.fullmatch(phrase) if rel else None
    if earlier and re.search(rf"PR #{earlier.group(1)}(?!\d)", line):  # the fixer named that fix itself, the verdict has its state
        phrase = ""
    elif earlier:
        state = EARLIER_STATE.get(rel.fix_state(("pr", earlier.group(1)))["state"], "")
        phrase = f"an earlier fix for this test, PR #{earlier.group(1)}, was merged" + state.format(branch=f"`{slack_escape(rel.branch)}`")
    history = (on_main(group) if rel else recurrence(group)) if nights else ""
    return "".join(f" · {p}" for p in (history, phrase) if p)


def release_fix(ref, repo, rel):
    """(state, text): what the release line has of the fix `ref` the fixer put in `fixed_by`, see ReleaseLine.fix_state."""
    found, branch = rel.fix_state(ref), f"`{slack_escape(rel.branch)}`"
    number = found.get("pr") or (ref[1] if ref[0] == "pr" else "")  # a lookup that failed still knows which kind was named
    fix = (link(found.get("url") or f"https://github.com/{repo}/pull/{number}", f"PR #{number}") if number
           else link(f"https://github.com/{repo}/commit/{ref[1]}", f"commit {ref[1][:10]}"))
    backport = link(found.get("backport_url"), f"PR #{found['backport']}") if found.get("backport") else ""
    return found["state"], {
        "in-run": f"{fix} is already in this run's commit and the spec still failed, so that fix did not hold",
        "after-run": f"fixed by {fix}, which reached {branch} after this run's commit{f' with {backport}' if backport else ''}. The next tag has it",
        "backport-open": f"fixed on main by {fix}. Backport {backport} to {branch} is open, not merged yet",
        "needs-backport": f"fixed on main by {fix}, not in {branch}. Needs a backport",
        "not-merged": f"a fix is open in {fix}, not merged on main yet",
    }.get(found["state"], f"fixed on main by {fix}, I could not check whether {branch} has it")


def shared_verdict(a, repo, rel):
    """(kind, text) for a release run's spec whose line needs nothing of its own, so specs with the same fix or ticket
    share one line: a fix in `fixed_by` or an existing issue, with no question, doubt, guard or rejected fix, and not a
    fix the run's commit already had. None otherwise; that spec keeps its own line with its name, see release_verdict."""
    if a.get("guard") or a.get("escalated") or a.get("action_taken") != "none" or REJECTED.search(a.get("reason") or "") or doubt(a):
        return None
    ref, ticket = fixed_ref(a, repo), a.get("ticket_url") or ""
    if ref:
        state, text = release_fix(ref, repo, rel)
        return None if state == "in-run" else ("quiet" if state == "after-run" else "attention", text)
    if TICKET_URL.match(ticket):
        return "quiet", f"already tracked in {link(ticket, ISSUE_ID.search(ticket).group(1))}, nothing new filed"
    return None


def release_verdict(label, a, fact, tags, repo, rel):
    """The line for a spec of a release run, where the fixer opens and files nothing: what the release line has of
    the fix it put in `fixed_by`, or its classification with nothing filed. None when the usual line fits (an existing
    issue, infra). Only `fixed_by` makes a spec fixed: a fix the reason names is shown for QA to check, because prose
    can name an older pull request for another failure."""
    cls, who = a.get("classification"), f" for {tags}" if tags else ""
    rejected = bool(REJECTED.search(a.get("reason") or ""))
    if a.get("guard"):
        return "attention", f"{label} ⚠️ the fixer {slack_escape(a['guard'])} in a triage-only run. Please check that nothing was opened"
    ref = fixed_ref(a, repo) if a.get("action_taken") == "none" and not rejected else None
    mentioned = None if ref else handled_ref(a.get("reason"), repo, skip_unrelated=False)
    check = ""
    if mentioned:
        kind, value = mentioned
        named = (link(f"https://github.com/{repo}/pull/{value}", f"PR #{value}") if kind == "pr"
                 else link(f"https://github.com/{repo}/commit/{value}", f"commit {value[:10]}"))
        check = f" The reason names {named} as a fix, but `fixed_by` is empty: please check whether it fixes this failure."
    if ref:
        state, text = release_fix(ref, repo, rel)
        ask = ""
        if a.get("escalated"):  # the fixer still has a question only a person can answer
            question = slack_escape(question_of(a.get("reason") or "")) or "see the run"
            ask = f" A person is needed{f' ({tags})' if tags else ''}: {sentence(question)}"
        return "quiet" if state == "after-run" and not ask else "attention", f"{label} {text}. {sentence(fact)}{ask}"
    if a.get("ticket_url"):
        return None
    if cls == "infra":  # the usual infra line reads a fix from the reason, a release line never does
        return ("attention" if check or a.get("escalated") else "quiet"), f"{label} infra, {sentence(fact)} Nothing filed{'.' + check if check else ''}"
    if cls in ("bug", "unclear"):
        what = "product bug, reported here first" if cls == "bug" else "could not decide, flaky or bug"
        question = slack_escape(asked(a.get("reason")))
        return "attention", f"{label} {what}, no issue filed{who}. {sentence(fact)}{f' {question}' if question else ''}{check}"
    if a.get("escalated") or rejected:
        question = slack_escape(question_of(a.get("reason") or "")) or "see the run"
        return "attention", f"{label} flaky test, no fix for this failure on main yet, and a person is needed{f' ({tags})' if tags else ''}: {sentence(question)}{check}"
    return "attention", f"{label} flaky test, no fix for this failure on main yet and none written in a release run. {sentence(fact)}{check}"


def group_entry(answer, teams, repo, states=None, group=None, known=None, rel=None):
    """The group's verdict line with what the reader should know next to it: how often the spec failed lately, what
    already tracks it, and what the fixer is not sure about when it said so. A line with a doubt is never `quiet`.
    `rel` is the release line of a release run, see release_verdict."""
    kind, text = group_verdict(answer, teams, repo, states, rel)
    text += context_tail(group, known, text, rel)
    note = doubt(answer.get("result") or {})
    if not note:
        return kind, text
    return "attention" if kind == "quiet" else kind, f"{text.rstrip('.')}. Not sure: {slack_escape(note)}"


def bullet(entry):
    """How a line starts: the group's short name, and for a release run's spec that spec on a line of its own above it."""
    name = f"*{label_of(entry.get('label'))}* →"
    return f"• `{slack_escape(entry['spec'])}`\n    {name}" if entry.get("spec") else f"• {name}"


def group_verdict(answer, teams, repo, states=None, rel=None):
    """One report line per group and what it means for the reader: `pending` (a PR is being verified, the thread hears
    more), `quiet` (nothing for a person to do) or `attention` (a ticket, a failed step, a rejected fix, an escalation).
    The line: the group, the verdict, what was done, one fact. A PR or ticket URL is used only when it is one of this
    repo's pull requests or a Linear issue, the same test agent_result.py applies; otherwise the plain line. `states` is
    what the thread already says about the bot's PRs, so a verification that ended first is not promised again."""
    label = bullet(answer)
    a = answer.get("result") or {}
    if not a:
        return "attention", f"{label} no answer, the fixer step failed, see the run"
    fact = slack_escape(short_fact(a.get("root_cause") or a.get("reason") or "")) or "no reason given"
    action, cls, pr, ticket = a.get("action_taken"), a.get("classification"), a.get("pr_url") or "", a.get("ticket_url") or ""
    pr_ok = pr_url_pattern(repo).match(pr) if pr else None
    ticket_ok = bool(ticket and TICKET_URL.match(ticket))
    quiet = "attention" if a.get("escalated") else "quiet"
    issue_team = [ISSUE_ID.search(ticket).group(1).split("-")[0]] if ticket_ok else []
    tags = team_tags(teams, (a.get("owner_team") or "").upper(), *asked_teams(a.get("reason"), teams), *issue_team)
    found = release_verdict(label, a, fact, tags, repo, rel) if rel else None
    if found:
        return found
    if action == "pr" and pr_ok:
        state, number = (states or {}).get(pr_ok.group(1)), link(pr, f"PR #{pr_ok.group(1)}")
        ask = ""
        if a.get("escalated"):  # the fix went in, and the fixer has a question only a person can answer
            question = slack_escape(question_of(a.get("reason") or "")) or "see the run"
            ask = f"{f' ({tags})' if tags else ''}: {sentence(question)}"
        if state == "verified":  # whether it is out of draft is said above; not repeated here, it could disagree
            return ("attention", f"{label} fix written, {number} is verified, see above, and a person is needed{ask}") if ask else ("quiet", f"{label} fix written, {number} is verified, see above")
        if state == "needs-person":
            return "attention", f"{label} fix written, {number} needs a person, see above" + (f", also for a question{ask}" if ask else "")
        if ask:
            return "attention", f"{label} fix written, {number} is being verified, and a person is needed{ask}"
        return "pending", f"{label} fix written, {number} is being verified"
    if action == "ticket" and ticket_ok:
        key = ISSUE_ID.search(ticket).group(1)
        what = "product bug" if cls == "bug" else "could not decide, flaky or bug"
        return "attention", f"{label} {what}, filed {link(ticket, key)}{f' for {tags}' if tags else ''}. {fact}"
    if ticket_ok:  # rule 3: an existing issue
        key = ISSUE_ID.search(ticket).group(1)
        if not a.get("escalated"):
            return quiet, f"{label} already tracked in {link(ticket, key)}, nothing new filed"
        question = slack_escape(question_of(a.get("reason") or a.get("root_cause") or "")) or "see the run"  # the question for the owning team is in the reason
        return quiet, f"{label} already tracked in {link(ticket, key)}{f' for {tags}' if tags else ''}, a person should look, {sentence(question)}"
    person = bool(REJECTED.search(a.get("reason") or "")) or bool(a.get("escalated"))
    handled = fixed_by(a, repo) if action == "none" and not ticket and not person else ""
    if cls == "infra":
        return quiet, f"{label} infra, {sentence(fact)} " + (f"{handled[0].upper()}{handled[1:]}, nothing filed" if handled else "Nothing filed")
    if action == "none" and not ticket:
        if handled:
            return "quiet", f"{label} {handled}, {sentence(fact)} Nothing filed"
        if person:
            return "attention", f"{label} {cls}, no fix written, {sentence(fact)} Needs a person, see the run"
        return "quiet", f"{label} already handled, {sentence(fact)} Nothing filed"
    return "attention", f"{label} {cls}, {fact}"


def group_line(answer, teams, repo, states=None, group=None, known=None, rel=None):
    return group_entry(answer, teams, repo, states, group, known, rel)[1]


def run_name(run_id, nightly_url, rel=None):
    """`nightly run 123` as a link, and for a release run the tag or branch it ran on with its release branch."""
    name = link(nightly_url, f"nightly run {run_id}")
    if not rel:
        return name
    ref, branch = slack_escape(rel.ref), slack_escape(rel.branch)
    return f"{name} on `{ref}`" + (f" ({branch})" if branch != ref else "")


def release_entries(answers, by_key, teams, repo, states, known, rel):
    """A release run's lines in the selection's order. Specs of one feature with the same fix or ticket and nothing of
    their own to say share one line with their count, `• *audit-iam* (3 specs): fixed on main by PR #9551, ...`; every
    other spec keeps its own line with its name and the fixer's reason or question, see group_entry."""
    rows, counts = [], {}
    for a in answers:
        group = by_key.get((a.get("label"), a.get("spec")))
        found = shared_verdict(a["result"], repo, rel) if a.get("result") else None
        if not found:
            rows.append(("own", group_entry(a, teams, repo, states, group, known, rel)))
            continue
        kind, text = found
        key = (label_of(a.get("label")), kind, f"{text}.{context_tail(group, known, text, rel, nights=False)}")
        if key not in counts:
            rows.append(("shared", key))
        counts[key] = counts.get(key, 0) + 1
    return [entry if how == "own" else (entry[1], f"• *{entry[0]}* ({counts[entry]} spec{'s' if counts[entry] != 1 else ''}): {entry[2]}")
            for how, entry in rows]


def details(run_url, rel=None):
    """The autopilot run's link; a release report sends the reader there for the spec names."""
    return f"{'Spec names and details: ' if rel else ''}{link(run_url, 'Autopilot run')}"


def report_text(run_id, groups, answers, run_url, qa_group, teams, skipped=(), repo="", states=None, nightly_url="", known=None, rel=None, with_link=True):
    specs = sum(len(g.get("specs") or []) + len(g.get("covered") or []) for g in list(groups) + list(skipped))
    total = len(groups) + len(skipped)
    count = f"{specs} failed spec{'s' if specs != 1 else ''}"
    if rel:
        lines = [f"🤖 *Flake fixer report* · `{slack_escape(rel.ref)}` {link(nightly_url, f'nightly run {run_id}')} · {count}, triage only", ""]
    else:
        lines = [f"🤖 *Flake fixer report* · {run_name(run_id, nightly_url)}", f"{count} in {total} group{'s' if total != 1 else ''}", ""]
    by_key = {(g.get("label"), g.get("spec")): g for g in groups}
    entries = (release_entries(answers, by_key, teams, repo, states, known, rel) if rel else
               [group_entry(a, teams, repo, states, by_key.get((a.get("label"), a.get("spec"))), known) for a in answers])
    entries += [("quiet" if str(g.get("skipped") or "").startswith("open PR #") else "attention", f"{bullet(g)} skipped, {slack_escape(g.get('skipped'))}")
                for g in skipped]
    kinds = {kind for kind, _ in entries}
    lines += [text for _, text in entries] + [""]
    if "pending" in kinds:
        lines.append("I reply here when a PR is ready for review or needs a person.")
    elif kinds == {"quiet"}:
        lines.append("No action needed.")
    lines.append(f"{details(run_url, rel) + ' · ' if with_link else ''}cc {tag(qa_group)}")
    return "\n".join(lines)


STOP_PHRASES = (("suite-failure: ", "suite-level failure ({}), not spec flakes"),
                ("too-many-failures: ", "too many failures ({}), that is infra, not flakes"),
                ("no-failures", "the run failed outside the specs, nothing to fix"))


def stop_phrase(reason):
    for prefix, phrase in STOP_PHRASES:
        if reason.startswith(prefix):
            return phrase.format(reason[len(prefix):]) if "{}" in phrase else phrase
    return reason


def load_answers(groups, answers_dir):
    """One entry per selected group, in the selection's order, with its fixer answer when the artifact exists. A
    release run has one group per spec, so several share a label and the spec tells them apart."""
    by_key = {}
    for f in glob.glob(os.path.join(answers_dir or "", "*", "agent-result.json")):
        inp = os.path.join(os.path.dirname(f), "agent-input.json")
        try:
            with open(f) as fh:
                result = json.load(fh)
            with open(inp) as fh:
                group = json.load(fh).get("group") or {}
            key = (group.get("label"), group.get("spec"))
        except (OSError, ValueError, AttributeError):
            continue
        if key[0]:
            by_key[key] = result if isinstance(result, dict) else {}
    return [{"label": g.get("label"), **({"spec": g["spec"]} if g.get("spec") else {}), "result": by_key.get((g.get("label"), g.get("spec")))} for g in groups]


def run_started(repo, run_id):
    """When the nightly started, as epoch seconds; the alert came after it."""
    stamp = gh_api(f"repos/{repo}/actions/runs/{run_id}").get("created_at")
    if not stamp:
        return 0
    return datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def record(out, summary, result):
    line = result.get("reason") or f"replied in thread {result['thread_ts']} of {result['channel']}"
    if out:
        with open(out, "w") as f:
            json.dump(result, f, indent=1)
    if summary:
        with open(summary, "a") as f:
            f.write(f"\nSlack: {line}\n")
    print(line)


def post_in_thread(token, channel, repo, run_id, run_url, marker, text, send, result, thread=None, messages=None, headers=False):
    """Finds the alert (unless given), skips a thread that already carries `marker` (its pattern and its name; with
    `headers` in a reply's first line only), posts `text`; fills `result`."""
    pattern, what = marker
    thread = thread or find_alert(token, channel, run_url, run_started(repo, run_id), send)
    if not thread:
        result["reason"] = f"no alert for nightly run {run_id} in the channel, nothing posted"
        return
    if already_replied(token, channel, thread, pattern, send, messages, headers):
        result.update(thread_ts=thread, reason=f"the thread already carries {what}, nothing posted")
        return
    posted = slack(token, "chat.postMessage", {"channel": channel, "thread_ts": thread, "text": text}, send)
    result.update(posted=True, thread_ts=thread, ts=posted.get("ts"))


def main(argv=None, send=http, env=None):
    env = os.environ if env is None else env
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=("handover", "needs-person", "report"), default="handover")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--pr", type=int, help="handover and needs-person: the bot's PR")
    parser.add_argument("--label", default="", help="handover and needs-person: the group's label filter")
    parser.add_argument("--verify", help="handover and needs-person: verify.json of the round")
    parser.add_argument("--groups", help="report: groups.json of the select step")
    parser.add_argument("--answers-dir", help="report: the directory holding one agent-result.json per group")
    parser.add_argument("--known", help="report: known.json of the select step; a missing file means no lookup ran")
    parser.add_argument("--run-url", default="", help="report: the autopilot run, for the Details link")
    parser.add_argument("--out")
    parser.add_argument("--summary")
    args = parser.parse_args(argv)
    token = env.get("SLACK_BOT_TOKEN", "")
    channel = env.get("SLACK_CHANNEL") or CHANNEL
    qa_group = env.get("SLACK_QA_GROUP", "")
    result = {"posted": False, "channel": channel, "mode": args.mode}
    pr = None
    if args.mode in ("handover", "needs-person") and args.pr and (token or env.get("QA_BOT_CLIENT_SECRET") or env.get("LINEAR_TOKEN")):
        pr = gh_api(f"repos/{args.repo}/pulls/{args.pr}")
        ticket_id, _ = ticket_of(pr.get("body"))
        if ticket_id:
            import linear_ticket  # here, not at the top: linear_ticket imports this module
            linear = "" if env.get("LINEAR_DRY_RUN", "true") == "true" else linear_ticket.linear_token(env)
            reply = linear_ticket.follow_up(args.mode, ticket_id, followup_text(args.mode, args.label, pr["html_url"], load_verify(args.verify), ""), args.pr,
                                            linear, not linear, pr.get("body") or "")
            result.update(reply, channel=None)
            record(args.out, args.summary, result)
            if args.summary and reply.get("body"):
                with open(args.summary, "a") as f:
                    f.write("\n".join("> " + line if line else ">" for line in reply["body"].rstrip("\n").split("\n")) + "\n")
            return 0
    if not token:
        result["reason"] = "no Slack bot token, nothing posted"
        record(args.out, args.summary, result)
        return 0
    if args.mode in ("handover", "needs-person"):
        if not args.pr:
            raise RuntimeError(f"--pr is required for {args.mode}")
        pr = pr or gh_api(f"repos/{args.repo}/pulls/{args.pr}")
        run_id, run_url = nightly_run(pr.get("body"))
        if not run_id:
            result["reason"] = "the PR body names no nightly run, nothing posted"
            record(args.out, args.summary, result)
            return 0
        text = followup_text(args.mode, args.label, pr["html_url"], load_verify(args.verify), qa_group)
        if args.mode == "handover":
            marker = (handover_marker(args.pr), f"PR #{args.pr} is verified")  # not the URL: a needs-person reply carries that too
        else:
            marker = (needs_person_marker(args.pr), f"PR #{args.pr} needs a person")
        post_in_thread(token, channel, args.repo, run_id, run_url, marker, text, send, result, headers=True)
        record(args.out, args.summary, result)
        return 0
    if not args.groups or not os.path.isfile(args.groups):
        raise RuntimeError(f"--groups is required for {args.mode}")
    with open(args.groups) as f:
        groups = json.load(f)
    run = groups.get("run") or {}
    run_id, run_url = str(run.get("run_id") or ""), run.get("url") or ""
    if not run_id or not run_url:
        result["reason"] = "groups.json names no nightly run, nothing posted"
        record(args.out, args.summary, result)
        return 0
    # A release run a person handed in: its nightly may have posted no alert.
    rel = ReleaseLine(args.repo, run["release"], run.get("head_sha") or "") if run.get("release") else None
    thread = find_alert(token, channel, run_url, run_started(args.repo, run_id), send)
    if not thread and not rel:
        result["reason"] = f"no alert for nightly run {run_id} in the channel, nothing posted"
        record(args.out, args.summary, result)
        return 0
    # The hand-over or needs-person replies may be there already; a release run's own earlier report can be the thread's first message.
    messages = thread_messages(token, channel, thread, send, parent=bool(rel)) if thread else []
    split = not thread and bool(args.run_url)
    if groups.get("stop_reason"):
        text = stopped_text(run_id, stop_phrase(groups["stop_reason"]), args.run_url, run_url, rel, with_link=not split)
        follow = link(args.run_url, "Autopilot run")
        marker = (stop_marker(run_id), f"skipped nightly run {run_id}")
    else:
        selected = groups.get("selected") or []
        known = None
        if args.known:  # a spec the lookup never reached (the step was killed, or wrote nothing) is not untracked: say so
            known = {"specs": {}}
            if os.path.isfile(args.known):
                try:
                    with open(args.known) as f:
                        known = json.load(f)
                except ValueError:  # cut mid-write: the specs read as not looked up
                    known = {"specs": {}}
            for g in selected:
                for s in g.get("specs") or []:
                    if isinstance(s, dict) and s.get("full_name") and s["full_name"] not in (known.get("specs") or {}):
                        known.setdefault("specs", {})[s["full_name"]] = {"flags": {"linear_failed": True}}
        text = report_text(run_id, selected, load_answers(selected, args.answers_dir), args.run_url, qa_group,
                           team_groups(env.get("SLACK_TEAM_GROUPS", "")), groups.get("skipped") or [], repo=args.repo, states=pr_states(messages),
                           nightly_url=run_url, known=known, rel=rel, with_link=not split)
        follow = details(args.run_url, rel)
        marker = (report_marker(run_id), f"report for nightly run {run_id}")
    if rel and args.run_url:
        marker = (re.escape(link(args.run_url, "Autopilot run")), "this autopilot run's report")
    if thread:
        post_in_thread(token, channel, args.repo, run_id, run_url, marker, text, send, result, thread=thread, messages=messages)
    else:
        posted = slack(token, "chat.postMessage", {"channel": channel, "text": text}, send)
        if split and posted.get("ts"):
            slack(token, "chat.postMessage", {"channel": channel, "thread_ts": posted["ts"], "text": follow}, send)
        result.update(posted=True, ts=posted.get("ts"), reason=f"no alert for nightly run {run_id} in the channel, posted the report as its own message")
    record(args.out, args.summary, result)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, OSError) as e:
        print(f"::warning::flake-autopilot: Slack reply failed: {e}")
        sys.exit(1)
