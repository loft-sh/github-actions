#!/usr/bin/env python3
"""What already exists for each failed spec, looked up before the fixer runs: the Linear issues that name the spec, its
file or its error, in every team and every state, and the bot's earlier pull requests for it, open, merged or declined.
The fixer reads this first; the Slack report names the ticket."""

import argparse
import hashlib
import json
import os
import re
import sys
import time
import urllib.parse

from collect_nightly import RUNNER_PATH_MARKER, gh_api, redact
from select_groups import TRUNCATED, names_spec, own_spec_text
from ticket_spec import LINEAR_API, auth_header, linear_token, linear_query  # noqa: F401 - one Linear client for both modes

ISSUES_QUERY = """query($term: String!, $first: Int!) {
  issues(first: $first, includeArchived: true, orderBy: updatedAt,
         filter: {or: [{title: {containsIgnoreCase: $term}}, {description: {containsIgnoreCase: $term}}]}) {
    nodes {
      identifier title url description createdAt updatedAt
      state { name type } team { key } labels { nodes { name } } assignee { displayName }
      comments(first: 50) { nodes { body createdAt user { displayName } } }
    }
  }
}"""
BOT_LOGIN = "vcluster-qa-bot"
REQUESTER_START = "<!-- flake-autopilot-requester "
REQUESTER = re.compile(r"<!-- flake-autopilot-requester ([\w-]{1,64}) -->")
ASKED_LINE = re.compile(r"Opened by the flake fixer bot for \[([A-Z][A-Z0-9]*-\d+)\]\(")
STATUS_BLOCK = re.compile(r"\A\s*<!-- flake-autopilot-status -->.*?<!-- /flake-autopilot-status -->", re.S)
BOT_LINES = {"believes it is a product bug": "bug", "could not decide whether this is a flaky test or a product bug": "unclear"}
OPEN_STATES = {"triage", "backlog", "unstarted", "started"}
KIND_RANK = {"bug": 0, "unclear": 1, "flake": 2, "other": 3}
WRAPPER = re.compile(r"^(?:Timed out after [\d.]+s\.?|Failed after [\d.]+s\.?|The function passed to \w+ failed at .*|Expected|"
                     r"to (?:equal|be|have|contain|succeed|match|not)\b.*|not to \w+.*|<[^>]*>: .*|\[?\.\.\..*|Context cancelled.*)$")
SECTIONS = re.compile(r"^##[ \t]+(?:Root cause|Change)[ \t]*$(.*?)(?=^##[ \t]|\Z)", re.M | re.S)
MIN_KEY, MAX_KEY = 12, 80
MIN_CLAUSE = 16
MAX_ISSUES = 5
MAX_PRS = 5
MAX_TEXT = 1500
MAX_COMMENT = 400
LAST_COMMENTS = 3
SEARCH_FIRST = 25
BUDGET_SECONDS = 180
OUT_OF_TIME = "lookup budget spent, this spec was not looked up"
SEARCH_PUNCTUATION = re.compile(r"[^\w\s./:-]")
STAMP_START = "<!-- flake-autopilot-specs "
STAMP = re.compile(r"<!-- flake-autopilot-specs (\{.*?\}) -->", re.S)
STAMP_VERSION = 2  # what a new block says it is
ERROR_SINCE = 2  # the version from which each spec carries the nightly's failure as the verification reads it, and its digest; bump both when that reading changes
MAX_STAMPED_ERROR = 2000


FAILURE_WRAPPER = re.compile(r"(?:timed out after [\d.]+s\.?|failed after [\d.]+s\.?|the function passed to (?:eventually|consistently) failed at \S+ with:"
                             r"|expected\s*<[^>]*>:.*|unexpected error:?|expected success, but got an error:?|\boccurred\b|<[^>]*>:\s*)", re.I)
GOMEGA_LINE = re.compile(r"^\s*(?:timed out after [\d.]+s\.?|failed after [\d.]+s\.?|the function passed to (?:eventually|consistently) failed at \S+ with:|expected:?"
                         r"|unexpected error:?|expected success, but got an error:?|occurred|[{}\[\]],?|(?:not )?to (?:be|equal|contain|have|match|succeed|satisfy)\b.*|/home/runner/\S+.*)\s*$", re.I)
TYPE_PREFIX = re.compile(r"^<[^>]*>:\s*")  # Gomega's `<*url.Error | 0x...>: ` in front of the error's own text
STRING_FIELD = re.compile(r'^s:\s*"(.*)",?$')  # the `s: "..."` line of a printed errorString
BARE_VALUE = re.compile(r'^(?:true|false|nil|<nil>|-?\d+(?:\.\d+)?|"[^"]*"|[{\[])$')  # an Expected or actual value, not a cause
VOLATILE = (  # what changes between two runs of the same failure: addresses, ports, pointer and object ids
    (re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b(?::\d{1,5})?"), "<addr>"),
    (re.compile(r"\b0x[0-9a-f]+\b"), "<hex>"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b"), "<uuid>"),
    (re.compile(r"\b[0-9a-f]{12,}\b"), "<hex>"),
)


def failure_core(text):
    """What a failure says once Gomega's wrapping is gone: the timing header, the `function passed to Eventually` line,
    the Expected clause, the `Unexpected error` form's braces and type names, and the runner paths carry no cause, so
    two unrelated timeouts must not read as the same failure, and the cause behind a type name is kept. Addresses,
    ports and hex ids are masked: a different pod IP in the same `connection refused` is the same cause."""
    kept = []
    for line in str(text or "").splitlines():
        line = line.strip()
        if not line or GOMEGA_LINE.match(line):
            continue
        line = STRING_FIELD.sub(r"\1", TYPE_PREFIX.sub("", line))
        if line and not BARE_VALUE.match(line) and line not in kept:
            kept.append(line)
    text = FAILURE_WRAPPER.sub(" ", " ".join(kept).lower())
    for pattern, mark in VOLATILE:
        text = pattern.sub(mark, text)
    return re.sub(r"\s+", " ", text).strip(" .:,;")


def message_keys(message):
    """What a person pastes from the failure: its first real line cut to a phrase, and that line's last clause when it
    is a sentence of its own (`the server is currently unable to handle the request`). The Gomega wrapping lines and
    the runner paths are not what anyone pastes."""
    for line in (message or "").splitlines():
        line = line.strip()
        if len(line) < MIN_KEY or WRAPPER.match(line) or RUNNER_PATH_MARKER in line:
            continue
        head = line[:MAX_KEY].rsplit(" ", 1)[0] if len(line) > MAX_KEY else line
        keys = [head.rstrip(" ,;:")]
        last = line.rsplit(": ", 1)[-1].strip().rstrip(".")
        if len(last) >= MIN_CLAUSE and last != keys[0]:
            clause = last if len(last) <= MAX_KEY else re.sub(r'[^\s/"=]*$', "", last[:MAX_KEY]).rstrip(' ,;:/"=')  # at a word or path separator, never inside an id
            whole = len(line) <= MAX_KEY  # the head is the whole line, not a cut prefix
            if len(clause) >= MIN_CLAUSE and clause != keys[0] and (clause not in keys[0] or (clause == last and whole)):  # a cut clause too short to mean anything, or one the cut head holds, is not stamped
                keys.append(clause)
        return keys
    return []


def spec_keys(spec):
    """The search terms of a spec: the ones its pull request was stamped with (the nightly's own), else built from the spec."""
    keys = spec.get("keys")
    if keys:
        return [(k["kind"], k["term"]) if isinstance(k, dict) else (k[0], k[1]) for k in keys]
    return keys_for(spec)


def stamped_error(message):
    """The nightly's failure for the stamp: its reading (`failure_core`: Gomega's wrapping gone, addresses and ids masked)
    cut at a cap and marked so when it is, for a person, and the digest of the whole reading, for the verification. A
    message the group selection cut for the agent gets no digest, nor does one that reads as nothing (a bare Gomega
    assertion): the verification then knows nothing, and does not guess."""
    message = (message or "").replace("\r\n", "\n").strip()
    truncated = message.endswith(TRUNCATED)
    core = failure_core(message[:-len(TRUNCATED)] if truncated else message)
    out = {"error": core[:MAX_STAMPED_ERROR]}
    if truncated or len(core) > MAX_STAMPED_ERROR:
        out["error_cut"] = True
    if core and not truncated:
        out["error_sha"] = hashlib.sha256(core.encode()).hexdigest()
    return out


def stamp_specs(known, specs):
    """What a pull request is stamped with for a revision: each spec's name, file and the nightly's search terms for the
    lookup, and the nightly's failure as the verification reads it, with its digest (`stamped_error`)."""
    out = []
    for s in specs:
        name = s.get("full_name")
        if not name:
            continue
        k = ((known or {}).get("specs") or {}).get(name) or {}
        keys = k.get("keys") or [{"kind": kind, "term": term} for kind, term in keys_for(s)]
        out.append({"full_name": name, **({"file": s["file"]} if s.get("file") else {}), "keys": keys, **stamped_error(s.get("failure_message"))})
    return out


def stamped(body, specs):
    """The body with one hidden block of the specs' search terms and errors, replaced when it is there already."""
    payload = json.dumps({"v": STAMP_VERSION, "specs": specs}).replace("-->", "--\\u003e").replace("--!>", "--!\\u003e")  # an arrow would end the hidden block; JSON reads \u003e back as >
    block = f"{STAMP_START}{payload} -->"
    body = (body or "").replace("\r\n", "\n")
    if STAMP.search(body):
        return STAMP.sub(lambda m: block, body)
    return body.rstrip("\n") + "\n\n" + block + "\n"


def with_requester(body, requester):
    """The body with one hidden line that names the Linear user who started a ticket run, replaced when it is there
    already. The replies that follow the PR mention that person; they run from the PR and know nothing else of the run."""
    if not REQUESTER.fullmatch(f"{REQUESTER_START}{requester} -->"):
        return body
    block, body = f"{REQUESTER_START}{requester} -->", (body or "").replace("\r\n", "\n")
    return REQUESTER.sub(lambda m: block, body) if REQUESTER.search(body) else body.rstrip("\n") + "\n\n" + block + "\n"


def requester_in(body):
    """The Linear user a ticket run's PR is stamped with, or ""."""
    m = REQUESTER.search(body or "")
    return m.group(1) if m else ""


def stamped_specs(body):
    """The specs a pull request's hidden block carries, or none. A block from before version 2 carries search terms
    only: an `error` in it is not the nightly's whole failure, so it is dropped."""
    m = STAMP.search((body or "").replace("\r\n", "\n"))
    if not m:
        return []
    try:
        data = json.loads(m.group(1))
        specs, version = data.get("specs") or [], int(data.get("v") or 1)
    except (ValueError, AttributeError, TypeError):
        return []
    specs = [s for s in specs if isinstance(s, dict) and s.get("full_name")]
    if version < ERROR_SINCE:
        specs = [{k: v for k, v in s.items() if k not in ("error", "error_cut", "error_sha")} for s in specs]
    return specs


def keys_for(spec):
    """The search terms of one spec, most specific first: its leaf text (the full name when the leaf is too short to
    mean anything), its file name, then its error."""
    keys = []
    leaf = spec.get("leaf") or ""
    name = leaf if len(leaf) >= MIN_KEY else spec.get("full_name") or ""
    if name:
        keys.append(("name", name))
    if spec.get("file"):
        keys.append(("file", os.path.basename(spec["file"])))
    keys += [("message", k) for k in message_keys(spec.get("failure_message"))]
    return keys


def issue_kind(issue):
    """`bug` (the team's label, or the bot's own bug line), `unclear` (the bot's unclear line), `flake`, else `other`."""
    labels = {lab.lower() for lab in issue["labels"]}
    if "kind-bug" in labels:
        return "bug"
    for line, kind in BOT_LINES.items():
        if line in issue["description"]:
            return kind
    if "e2e-flake" in labels or re.search(r"\bflak", issue["title"].lower()):
        return "flake"
    return "other"


def issue_entry(node, matched):
    comments = sorted((node.get("comments") or {}).get("nodes") or [], key=lambda c: c.get("createdAt") or "")[-LAST_COMMENTS:]
    issue = {
        "id": node["identifier"], "url": node.get("url") or "", "title": node.get("title") or "",
        "team": (node.get("team") or {}).get("key") or "", "state": (node.get("state") or {}).get("name") or "",
        "open": (node.get("state") or {}).get("type") in OPEN_STATES,
        "labels": [lab["name"] for lab in ((node.get("labels") or {}).get("nodes") or [])],
        "assignee": (node.get("assignee") or {}).get("displayName") or "",
        "created_at": node.get("createdAt") or "", "updated_at": node.get("updatedAt") or "",
        "matched": sorted(matched),
        "description": redact((node.get("description") or "")[:MAX_TEXT]),
        "comments": [{"by": (c.get("user") or {}).get("displayName") or "", "at": c.get("createdAt") or "",
                      "text": redact((c.get("body") or "")[:MAX_COMMENT])} for c in comments],
    }
    issue["kind"] = issue_kind(issue)
    return issue


def issue_rank(issue):
    """Open first, the spec's own before the rest, a name match before a file or error match, a bug before the rest:
    the cap on the list never drops the issue a flag points at."""
    return (not issue["open"], not own_issue(issue), "name" not in issue["matched"], KIND_RANK.get(issue["kind"], 9))


def flagged_first(items, ids, key):
    """`items` with the ones the flags point at in front, each part in its order, so the cap never drops them."""
    return [i for i in items if i[key] in ids] + [i for i in items if i[key] not in ids]


def linear_issues(token, keys, query=linear_query, full_name="", asked=""):
    """Every issue a key finds, once, with the keys that found it, the ones that matter first: open before closed, the
    spec's own before the rest, a name match before a file or error match, a bug before the rest, newest first. A hit
    on the leaf text alone, with the whole spec name nowhere in the issue, is `leaf`: another spec can share the leaf.
    The issues the flags come from (the first own open one, the first own open bug and unclear ticket) survive the
    cap whatever outranks them. A key's failure is kept as text. `asked` is the ticket a person started the run from:
    it is the request, not an issue that already tracks the spec, so it is left out and sets no flag."""
    found, errors = {}, []
    for kind, term in keys:
        try:
            nodes = (query(token, ISSUES_QUERY, {"term": term, "first": SEARCH_FIRST}).get("issues") or {}).get("nodes") or []
        except Exception as e:  # noqa: BLE001 - one key's failure must not hide what the other keys find
            errors.append(f"Linear search for {kind} {term!r}: {redact(str(e))[:200]}")
            continue
        for node in nodes:  # what the issue says decides the kinds, not only the key that found it
            if asked and node["identifier"].upper() == asked.upper():
                continue
            whole = names_spec(f"{node.get('title') or ''}\n{node.get('description') or ''}", full_name) if full_name else None
            hit = ("leaf" if whole is False else "name") if kind == "name" else kind
            kinds = found.setdefault(node["identifier"], (node, set()))[1]
            kinds.add(hit)
            if whole:
                kinds.add("name")
    issues = [issue_entry(node, matched) for node, matched in found.values()]
    issues.sort(key=lambda i: i["updated_at"], reverse=True)
    issues.sort(key=issue_rank)
    own_open = [i for i in issues if i["open"] and own_issue(i)]
    keep = {i["id"] for i in own_open[:1]} | {next((i["id"] for i in own_open if i["kind"] == k), None) for k in ("bug", "unclear")}
    return flagged_first(issues, keep - {None}, "id")[:MAX_ISSUES], errors


def pr_summary(body):
    """The PR's own account: its `## Root cause` and `## Change` sections, else the head of the body."""
    parts = [m.group(1).strip() for m in SECTIONS.finditer((body or "").replace("\r\n", "\n"))]
    return redact(("\n".join(parts) if parts else (body or ""))[:MAX_TEXT])


def pr_light(item, matched):
    """What a search hit says about a pull request on its own: enough for the flags, without a call per PR."""
    author = (item.get("user") or {}).get("login") or ""
    state = "merged" if (item.get("pull_request") or {}).get("merged_at") else item.get("state") or ""
    bot = BOT_LOGIN in author
    return {"number": item["number"], "url": item.get("html_url") or "", "title": item.get("title") or "", "state": state,
            "draft": bool(item.get("draft")), "bot": bot, "declined": bot and state == "closed",
            "created_at": item.get("created_at") or "", "closed_at": item.get("closed_at") or "", "matched": sorted(matched)}


def pr_entry(repo, item, matched, api=gh_api):
    number = item["number"]
    pr = {**pr_light(item, matched), "reviews": [], "last_comment": {}, "summary": pr_summary(item.get("body"))}
    try:
        for r in api(f"repos/{repo}/pulls/{number}/reviews?per_page=100"):
            login = (r.get("user") or {}).get("login") or ""
            if r.get("state") in ("CHANGES_REQUESTED", "APPROVED") and not login.endswith("[bot]"):
                pr["reviews"].append({"by": login, "state": r["state"].lower(), "said": redact((r.get("body") or "")[:MAX_COMMENT])})
        people = [c for c in api(f"repos/{repo}/issues/{number}/comments?per_page=100") if (c.get("user") or {}).get("type") != "Bot"]
        if people:
            c = people[-1]
            pr["last_comment"] = {"by": (c.get("user") or {}).get("login") or "", "at": c.get("created_at") or "",
                                  "text": redact((c.get("body") or "")[:MAX_COMMENT])}
    except Exception as e:  # noqa: BLE001 - the PR itself is still known
        pr["error"] = redact(str(e))[:200]
    return pr


def names_file(body, file_name):
    return bool(file_name) and file_name in body


def bot_prs(repo, spec, keys, api=gh_api, exclude=None):
    """The bot's pull requests that name the spec or its file, in every state, newest first; a search's failure is text.
    GitHub's search drops a quoted phrase with an apostrophe in it, so the phrase goes without punctuation and the
    body decides the match. `exclude` is the pull request under revision: its own draft is not an earlier fix."""
    found, errors = {}, []
    file_name = os.path.basename(spec.get("file") or "")
    for kind, term in keys:
        if kind == "message":
            continue
        q = f'repo:{repo} is:pr label:flake-autopilot "{SEARCH_PUNCTUATION.sub(" ", term)}"'
        try:
            items = api("search/issues?per_page=20&q=" + urllib.parse.quote(q, safe="")).get("items") or []
        except Exception as e:  # noqa: BLE001
            errors.append(f"GitHub search for {kind} {term!r}: {redact(str(e))[:200]}")
            continue
        for item in items:
            if exclude and item.get("number") == exclude:
                continue
            text = own_spec_text(item.get("body"))  # the body decides the kinds: a PR found by the file that names the spec is its own
            kinds = {k for k, yes in (("name", names_spec(text, spec.get("full_name") or "")), ("file", names_file(text, file_name))) if yes}
            if kinds:
                found.setdefault(item["number"], (item, set()))[1].update(kinds)
    light = sorted((pr_light(item, matched) for item, matched in found.values()), key=lambda p: p["created_at"], reverse=True)
    flags = flags_of([], light)  # from every hit, before the cap: the PRs they point at are kept whatever is newer
    picked = flagged_first(light, {flags.get(k) for k in ("open_pr", "declined_fix", "merged_fix")} - {None}, "number")[:MAX_PRS]
    return [pr_entry(repo, found[p["number"]][0], found[p["number"]][1], api) for p in picked], errors


def own_issue(issue):
    """An issue about this spec: it names the whole spec, or it names both the file and the error line. One that
    shares only the file (a sibling's ticket), only an error clause, or the leaf text (two specs can share an `It`
    text, in one file or across files) is context the fixer still sees."""
    matched = set(issue.get("matched") or [])
    return "name" in matched or {"file", "message"} <= matched


def flags_of(issues, prs):
    """The facts the fixer's rules key on. `issues` come best first, `prs` newest first. An issue or a PR counts only
    when it is about the spec itself (`own_issue`, a PR's `## Spec` section); the rest is context."""
    open_issues = [i for i in issues if i["open"] and own_issue(i)]
    flags = {"product_bug_open": any(i["kind"] == "bug" for i in open_issues),
             "unclear_open": any(i["kind"] == "unclear" for i in open_issues)}
    if open_issues:
        flags["open_issue"] = open_issues[0]["id"]
    own = [p for p in prs if "name" in p.get("matched", [])]
    for key, pick in (("open_pr", lambda p: p["state"] == "open"), ("declined_fix", lambda p: p["declined"]),
                      ("merged_fix", lambda p: p["bot"] and p["state"] == "merged")):
        hit = next((p for p in own if pick(p)), None)
        if hit:
            flags[key] = hit["number"]
    return flags


def lookup(repo, spec, token, query=linear_query, api=gh_api, exclude_pr=None, no_token="", asked=""):
    keys = spec_keys(spec)
    if not keys:
        return {"keys": [], "issues": [], "prs": [], "flags": flags_of([], []), "errors": ["nothing to search for"]}
    issues, errors = (linear_issues(token, keys, query, spec.get("full_name") or "", asked) if token else ([], [no_token or "no LINEAR_TOKEN, Linear was not searched"]))
    prs, pr_errors = bot_prs(repo, spec, keys, api, exclude=exclude_pr)
    flags = flags_of(issues, prs)
    if not token or len(errors) == len(keys):  # nothing was searched: the issue flags say nothing either way
        flags["linear_failed"] = True
    return {"keys": [{"kind": k, "term": t} for k, t in keys], "issues": issues, "prs": prs, "flags": flags, "errors": errors + pr_errors}


def build(repo, groups, token, query=linear_query, api=gh_api, now=time.time, budget=BUDGET_SECONDS, save=None, exclude_pr=None, no_token="", asked=""):
    """One lookup per spec within a time budget: a slow or hanging search costs the specs after it their lookup,
    never the fixer its run. `save` keeps what was found after each spec, so a step killed by its own time cap
    still leaves the earlier specs' lookups behind."""
    specs, deadline = {}, now() + budget
    for g in groups:
        for s in g.get("specs") or []:
            if not s.get("full_name") or s["full_name"] in specs:
                continue
            if now() >= deadline:
                specs[s["full_name"]] = {"keys": [], "issues": [], "prs": [], "flags": {**flags_of([], []), "linear_failed": True}, "errors": [OUT_OF_TIME]}
            else:
                specs[s["full_name"]] = lookup(repo, s, token, query, api, exclude_pr=exclude_pr, no_token=no_token, asked=asked)
            if save:
                save({"repo": repo, "specs": specs})
    return {"repo": repo, "specs": specs}


def issue_phrase(issue):
    return f"{issue['id']} ({issue['team']}, {issue['state']}, {issue['kind']}, by {' and '.join(issue['matched'])})"


def pr_phrase(pr):
    said = next((r for r in pr["reviews"] if r["state"] == "changes_requested"), None)
    tail = f", changes requested by {said['by']}" if said else (", draft" if pr["draft"] and pr["state"] == "open" else "")
    return f"#{pr['number']} {pr['state']}{tail}"


def flag_phrases(flags):
    names = {"open_issue": "open issue {}", "product_bug_open": "a product bug is open", "unclear_open": "an unclear ticket is open",
             "open_pr": "open PR #{}", "declined_fix": "an earlier fix PR #{} was declined", "merged_fix": "an earlier fix PR #{} was merged",
             "linear_failed": "Linear was not searched"}
    return [names[k].format(flags[k]) for k in names if flags.get(k)]


def write_summary(path, known):
    lines = ["", "### What already exists for the failed specs", "",
             "| Spec | Linear | Bot PRs | Flags |", "| --- | --- | --- | --- |"]
    for name, k in known["specs"].items():
        issues = ", ".join(f"[{issue_phrase(i)}]({i['url']})" if i["url"] else issue_phrase(i) for i in k["issues"]) or "none"
        prs = ", ".join(f"[{pr_phrase(p)}]({p['url']})" if p["url"] else pr_phrase(p) for p in k["prs"]) or "none"
        lines.append(f"| {name} | {issues} | {prs} | {', '.join(flag_phrases(k['flags'])) or '-'} |")
    errors = [e for k in known["specs"].values() for e in k["errors"]]
    if not known["specs"]:
        lines.append("| no spec selected | | | |")
    if errors:
        lines += ["", "Lookups that failed, so the fixer may not see everything:"] + [f"- {e}" for e in sorted(set(errors))]
    with open(path, "a") as f:
        f.write("\n".join(lines) + "\n")


def asked_in_pr(repo, number, api=gh_api):
    """The ticket a ticket run's PR names on its first line, the one below the verification's status block; "" for a
    nightly's PR or one that cannot be read."""
    try:
        body = STATUS_BLOCK.sub("", api(f"repos/{repo}/pulls/{number}").get("body") or "")
        m = ASKED_LINE.match((body.strip().splitlines() or [""])[0])
        return m.group(1) if m else ""
    except Exception:  # noqa: BLE001 - the lookup still runs, with the ticket in it
        return ""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="loft-sh/loft-enterprise")
    ap.add_argument("--groups", help="groups.json from select_groups.py")
    ap.add_argument("--verify", help="verify.json from verify_fix.py: the PR's own specs, for a revision")
    ap.add_argument("--ticket", help="ticket.json of a run a person started from a ticket: that ticket is left out of the lookup")
    ap.add_argument("--out", required=True)
    ap.add_argument("--summary")
    args = ap.parse_args()
    exclude_pr, asked = None, ""
    if args.ticket and os.path.exists(args.ticket):
        with open(args.ticket) as f:
            asked = (json.load(f).get("ticket") or {}).get("id") or ""
    if args.groups:
        with open(args.groups) as f:
            groups = json.load(f).get("selected") or []
    elif args.verify:
        with open(args.verify) as f:
            verify = json.load(f)
        specs = {s["full_name"]: dict(s) for s in verify.get("specs") or [] if s.get("full_name")}  # from the PR body: name, file, error, stamped terms
        for n in sorted(set(verify.get("targets") or []) | {n for r in verify.get("runs") or [] for n in (r.get("targets") or {})}):
            specs.setdefault(n, {"full_name": n})
        for r in verify.get("runs") or []:  # a draft from before the stamp: the error the spec failed with at the PR head is the next best
            for n, msg in (r.get("failed") or {}).items():
                if n in specs and not specs[n].get("keys") and not specs[n].get("failure_message") and isinstance(msg, str):
                    specs[n]["failure_message"] = msg
        groups = [{"label": verify.get("filter") or "", "specs": [specs[n] for n in sorted(specs)]}]
        exclude_pr = verify.get("pr")
        asked = asked or (asked_in_pr(args.repo, exclude_pr, gh_api) if exclude_pr else "")
    else:
        ap.error("--groups or --verify is required")
    try:
        token, no_token = linear_token(os.environ), ""
    except Exception as e:  # noqa: BLE001 - Linear down or the sign-in refused: the GitHub side still runs
        token, no_token = "", f"Linear sign-in failed, Linear was not searched: {redact(str(e))[:200]}"

    def save(known):  # whole or absent: a step killed mid-write must not leave half a file for the readers
        tmp = args.out + ".tmp"
        with open(tmp, "w") as f:
            json.dump(known, f, indent=2)
        os.replace(tmp, args.out)
    known = build(args.repo, groups, token, query=linear_query, api=gh_api, save=save, exclude_pr=exclude_pr, no_token=no_token, asked=asked)
    save(known)
    if args.summary:
        write_summary(args.summary, known)
    for name, k in known["specs"].items():
        for e in k["errors"]:
            print(f"::warning::{name}: {e}", file=sys.stderr)
    print(f"wrote {args.out}: {len(known['specs'])} specs, "
          f"{sum(len(k['issues']) for k in known['specs'].values())} issues, {sum(len(k['prs']) for k in known['specs'].values())} bot PRs", file=sys.stderr)


if __name__ == "__main__":
    main()
