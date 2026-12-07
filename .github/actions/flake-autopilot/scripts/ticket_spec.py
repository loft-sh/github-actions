#!/usr/bin/env python3
"""Ticket mode of the flake autopilot: read a flaky-test ticket from Linear and find the nightly spec it names.
The ticket names a test, not a run, so the spec and its history over the last nightly reports come from here."""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

from collect_nightly import FAIL_STATES, fetch_reports, list_runs, path_map, RUNNER_PATH_MARKER, setting, test_roots, trim_path, window_entry, write_output
from select_groups import NODE_MARKER, history_marks  # noqa: F401 - the same marker the lookup strips when it matches a ticket

LINEAR_API = "https://api.linear.app/graphql"
TOKEN_URL = "https://api.linear.app/oauth/token"
QA_BOT_SCOPES = "read,write,app:mentionable"
ISSUE_ID = re.compile(r"^[A-Z][A-Z0-9]*-[0-9]+$")
ISSUE_QUERY = """query($id: String!) {
  issue(id: $id) {
    id identifier title description url
    state { name type }
    team { key }
    labels { nodes { name } }
  }
}"""
SPEC_KEYWORD = re.compile(r"(?i)^[\s*\-#>]*(?:\*\*)?(?:spec|failing test|flaky test|test)\b(?:\*\*)?\s*:?\s*(.*)$")
BACKTICK_RUN = re.compile(r"`[^`\n]+`(?:[ \t]*(?:→|->|>)[ \t]*`[^`\n]+`)*")
BACKTICKED = re.compile(r"`([^`\n]+)`")
QUOTED = re.compile(r"[\"“]([^\"”\n]{12,})[\"”]")
GO_FILE = r"^((?:{roots}[\w./-]+/)?[\w.-]+\.go)(?::(\d+))?$"
GO_FILE_ANY = r"(?<![\w/.-])((?:{roots}[\w./-]*/)?[\w.-]+\.go)(?::(\d+))?(?![\w/])"
LABEL_LIST = re.compile(r"\s*\[[^\]]*\]\s*$")
LABEL_WORDS = re.compile(r"^(?:[\w:-]+(?: [\w:-]+)?)(?:, [\w:-]+(?: [\w:-]+)?)+$")
ALTERNATION = re.compile(r"<([^<>|]+(?:\|[^<>|]+)+)>")
FENCE = re.compile(r"^\s*```")
TITLE_PREFIX = re.compile(r"(?i)^\s*\[?flaky(?: test| e2e)?\]?\s*[:\-]?\s*")
PATH_TOKEN = re.compile(r"^(?:\.{1,2}/|/[^/]+/[^/]+/|\S*\.go(?::\d+)?$|\S*github\.com/|\S*/vendor/)")
KINDS = ("spec-line", "text", "title", "quoted", "code-line", "bare-title", "file")
MIN_TEXT_WORDS = 3
MIN_NORM_CHARS = 12
MAX_MATCHES = 25
MAX_CANDIDATES = 40


def auth_header(token):
    return token if token.startswith("lin_api_") else "Bearer " + token


def linear_query(token, query, variables):
    body = json.dumps({"query": query, "variables": variables}).encode()
    req = urllib.request.Request(LINEAR_API, data=body, headers={"Content-Type": "application/json", "Authorization": auth_header(token)})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.load(resp)
    if data.get("errors"):
        raise RuntimeError("Linear: " + "; ".join(e.get("message", "") for e in data["errors"]))
    return data.get("data") or {}


def mint_token(client_id, client_secret, send=urllib.request.urlopen):
    """A QA Bot token from the client-credentials grant. Such a token lasts 30 days and cannot be refreshed, so a run
    mints its own and none is stored. linear-webhook-service and the flake fixer request the same scope set: Linear
    revokes their tokens when a request names another one."""
    form = {"grant_type": "client_credentials", "scope": QA_BOT_SCOPES, "client_id": client_id, "client_secret": client_secret}
    req = urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode(form).encode(), headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with send(req, timeout=30) as resp:
            token = json.load(resp).get("access_token")
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Linear refused the QA Bot token request (HTTP {e.code}); check QA_BOT_CLIENT_ID and QA_BOT_CLIENT_SECRET") from None
    except (OSError, ValueError, AttributeError):
        raise RuntimeError("the QA Bot token request got no usable answer from Linear") from None
    if not (isinstance(token, str) and token.strip()):
        raise RuntimeError("Linear answered the QA Bot token request without a token")
    if os.environ.get("GITHUB_ACTIONS") == "true":
        print(f"::add-mask::{token}", flush=True)
    return token


def linear_token(env):
    """The token for Linear: one minted for this run when the QA Bot client secret is set, else LINEAR_TOKEN, a stored
    key the workflows only read with. A secret that is set never falls back to the stored key."""
    secret, client_id = (env.get("QA_BOT_CLIENT_SECRET") or "").strip(), (env.get("QA_BOT_CLIENT_ID") or "").strip()
    if not secret:
        return env.get("LINEAR_TOKEN") or ""
    if not client_id:
        raise RuntimeError("QA_BOT_CLIENT_SECRET is set without QA_BOT_CLIENT_ID")
    return mint_token(client_id, secret)


def read_ticket(issue_id, token):
    issue = linear_query(token, ISSUE_QUERY, {"id": issue_id}).get("issue")
    if not issue:
        raise RuntimeError(f"ticket {issue_id} not found in Linear")
    return {
        "id": issue["identifier"],
        "uuid": issue["id"],
        "title": issue.get("title") or "",
        "description": issue.get("description") or "",
        "url": issue.get("url"),
        "state": issue.get("state") or {},
        "team": (issue.get("team") or {}).get("key"),
        "labels": [lab["name"] for lab in ((issue.get("labels") or {}).get("nodes") or [])],
    }


def norm(text):
    text = NODE_MARKER.sub(" ", text)
    text = re.sub(r"->|[>→\"“”]", " ", text)
    return re.sub(r"\s+", " ", text).strip().lower()


def expand(text):
    """`with <token_inline|token_secret> authentication` names two specs: one text per alternative."""
    m = ALTERNATION.search(text)
    if not m:
        return [text]
    return [v for option in m.group(1).split("|") for v in expand(text[:m.start()] + option + text[m.end():])]


def phrases(line):
    """The backticked strings of a line; strings joined by an arrow or a `>` form one phrase."""
    return [" ".join(p.strip() for p in BACKTICKED.findall(m.group(0))) for m in BACKTICK_RUN.finditer(line)]


def file_roots():
    """What a ticket may put before a test file: the test roots, and the prefixes the path map rewrites, for a path
    copied from a raw report. A match goes through `trim_path`, so the candidate names the file the catalog has."""
    roots = [*test_roots(), *(reported for reported, _ in path_map())]
    return "(?:" + "|".join(re.escape(r) for r in dict.fromkeys(roots)) + ")"


def file_candidate(m):
    return {"text": trim_path(m.group(1)), "kind": "file", "line": int(m.group(2)) if m.group(2) else None}


def go_file(text):
    """The test file a whole phrase names, with its line, else None."""
    m = re.match(GO_FILE.replace("{roots}", file_roots()), text)
    return file_candidate(m) if m else None


def go_files(text):
    """Every test file named in running text, each with its line."""
    return [file_candidate(m) for m in re.finditer(GO_FILE_ANY.replace("{roots}", file_roots()), text)]


def classify_phrase(text):
    text = LABEL_LIST.sub("", text).strip()
    file = go_file(text)
    if file:
        return file
    if text.startswith("[") or len(text.split()) < MIN_TEXT_WORDS or LABEL_WORDS.match(text):
        return None
    return {"text": text, "kind": "text"}


def candidates(ticket):
    """What the ticket may call the spec, most trustworthy first: the phrases on a `Spec:` or `Failing test` line,
    the other backticked phrases, the title's backticked or quoted part, the quoted parts of the body, the lines
    of its code blocks, the title's first clause when nothing in it was marked, then the Go files it names."""
    found = []

    def add(cand):
        if not cand:
            return
        same = next((c for c in found if c["text"] == cand["text"]), None)
        if same is None:
            found.append(cand)
        elif cand.get("line") and not same.get("line"):
            same["line"] = cand["line"]

    text = re.sub(r"\S*" + re.escape(RUNNER_PATH_MARKER), "", ticket.get("description") or "")
    lines = text.replace("\r\n", "\n").split("\n")
    in_fence, pending = False, False
    for line in lines:
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            code = LABEL_LIST.sub("", NODE_MARKER.sub(" ", re.sub(r"^\s*(?:•|\[FAIL(?:ED)?\])\s*", "", line))).strip()
            if len(code.split()) >= 4 and not any(PATH_TOKEN.match(tok) for tok in code.split()):
                add({"text": re.sub(r"\s+", " ", code), "kind": "code-line"})
            continue
        m = SPEC_KEYWORD.match(line)
        if not m and not (pending and line.strip()):
            continue
        on_line = [classify_phrase(p) for p in phrases(m.group(1) if m else line)]
        for c in on_line:
            if c and c["kind"] == "text":
                c["kind"] = "spec-line"
            add(c)
        pending = bool(m) and not any(on_line)
    for line in lines:
        for p in phrases(line):
            add(classify_phrase(p))
    title = ticket.get("title") or ""
    for p in phrases(title):
        c = classify_phrase(p)
        if c and c["kind"] == "text":
            c["kind"] = "title"
        add(c)
    for q in QUOTED.findall(title):
        add({"text": q.strip(), "kind": "title"})
    if not any(c["kind"] == "title" for c in found):
        bare = re.split(r"\s+[—–-]\s+", TITLE_PREFIX.sub("", title), maxsplit=1)[0].strip()
        if len(bare.split()) >= MIN_TEXT_WORDS:
            add({"text": bare, "kind": "bare-title"})
    for q in QUOTED.findall(re.sub(r"```.*?```", "", text, flags=re.S)):
        if len(q.split()) >= MIN_TEXT_WORDS and not LABEL_WORDS.match(q.strip()):
            add({"text": q.strip(), "kind": "quoted"})
    for file in go_files(text):
        add(file)
    found.sort(key=lambda c: KINDS.index(c["kind"]))
    return found[:MAX_CANDIDATES]


def catalog_of(runs, parsed):
    """Every spec of the window with its state per run (newest first), its file and line from the newest report."""
    specs = {}
    for i, p in enumerate(parsed):
        if not p:
            continue
        for name, sp in p["specs"].items():
            entry = specs.setdefault(name, {"file": sp["file"], "line": sp["line"], "labels": sp["labels"], "containers": sp["containers"], "leaf": sp["leaf"], "suite": sp.get("suite", ""), "history": [None] * len(runs)})
            entry["history"][i] = sp["state"]
    for entry in specs.values():
        entry["history"] = [s or ("no-report" if parsed[i] is None else "absent") for i, s in enumerate(entry["history"])]
    return {"window": [window_entry(r, p is not None) for r, p in zip(runs, parsed)], "specs": specs}


def fetch_catalog(repo, workflow, count):
    runs = list_runs(repo, workflow, count)
    return catalog_of(runs, fetch_reports(repo, runs))


def text_hits(cand, normed, exact_only=False):
    hits = {}
    for variant in expand(cand["text"]):
        n = norm(variant)
        if len(n) < MIN_NORM_CHARS:
            continue
        for name, sn in normed.items():
            if n == sn:
                hits[name] = "exact"
            elif not exact_only and (n in sn or (sn in n and len(sn) >= 2 * MIN_NORM_CHARS)):
                hits.setdefault(name, "contains")
    return hits


def specs_in_file(path, specs):
    return [n for n, sp in specs.items() if sp.get("file") == path or ("/" not in path and (sp.get("file") or "").endswith("/" + path))]


def file_hits(cand, specs):
    in_file = specs_in_file(cand["text"], specs)
    line = cand.get("line")
    if line and in_file:
        below = [n for n in in_file if (specs[n].get("line") or 0) <= line]
        if below:
            top = max(specs[n]["line"] for n in below)
            at = [n for n in below if specs[n]["line"] == top]
            if len(at) == 1:
                return {at[0]: "file-line"}
    return {n: "file" for n in in_file}


def narrow_by_files(hits, cands, specs):
    """Several specs by name but files named too: keep the ones in any named file. A line is no help here, the
    ticket's line is often an assertion in a helper the variants share."""
    named = set()
    for cand in [c for c in cands if c["kind"] == "file"]:
        named.update(specs_in_file(cand["text"], specs))
    both = {n: h for n, h in hits.items() if n in named}
    if both and len(both) < len(hits):
        return both
    return hits


def present(history, i):
    return 0 <= i < len(history) and history[i] not in ("absent", "no-report")


def spec_entry(name, spec, window, how, specs=None):
    """The spec with its history, and the newest report night's view: whether it ran then, and how many other
    specs of its file did, which tells a removed spec from a suite that stopped running."""
    history = spec["history"]
    failed = next((i for i, s in enumerate(history) if s in FAIL_STATES), None)
    ran = next((i for i, s in enumerate(history) if s not in ("absent", "no-report")), None)
    newest = next((i for i, w in enumerate(window) if w.get("report_found")), -1)
    return {
        "full_name": name,
        "how": how,
        "file": spec.get("file"),
        "line": spec.get("line"),
        "labels": spec.get("labels", []),
        "containers": spec.get("containers", []),
        "leaf": spec.get("leaf", ""),
        "suite": spec.get("suite", ""),
        "container_specs": sorted(n for n, sp in (specs or {}).items() if sp.get("containers") == spec.get("containers")) or [name],
        "history": history,
        "fails_in_window": sum(1 for s in history if s in FAIL_STATES),
        "passes_in_window": sum(1 for s in history if s == "passed"),
        "in_latest": present(history, newest),
        "file_live": sum(1 for n, sp in (specs or {}).items() if n != name and sp.get("file") and sp.get("file") == spec.get("file") and present(sp.get("history") or [], newest)),
        "last_failed": window[failed] if failed is not None else None,
        "last_ran": window[ran] if ran is not None else None,
    }


def resolve(ticket, catalog):
    """The spec the ticket is about: the most trustworthy kind of candidate that names any spec decides, so a
    `Spec:` line that names one spec is not widened by a phrase further down. Exact names beat partial ones."""
    specs, window = catalog["specs"], catalog["window"]
    normed = {name: norm(name) for name in specs}
    cands = candidates(ticket)
    hits, kind_used = {}, ""
    for kind in KINDS:
        for cand in [c for c in cands if c["kind"] == kind]:
            if kind == "file":
                found = file_hits(cand, specs)
            else:
                found = text_hits(cand, normed, exact_only=(kind == "code-line"))
            for name, how in found.items():
                if hits.get(name) != "exact":
                    hits[name] = how
        if hits:
            kind_used = kind
            break
    if any(how == "exact" for how in hits.values()):
        hits = {n: h for n, h in hits.items() if h == "exact"}
    if len(hits) > 1 and kind_used != "file":
        hits = narrow_by_files(hits, cands, specs)
    matches = sorted((spec_entry(n, specs[n], window, h, specs) for n, h in hits.items()), key=lambda m: (not m["in_latest"], -m["fails_in_window"], m["full_name"]))
    status = "one" if len(matches) == 1 else ("many" if matches else "none")
    return {
        "ticket": ticket,
        "candidates": cands,
        "status": status,
        "matched_by": kind_used,
        "spec": matches[0] if status == "one" else None,
        "matches": matches[:MAX_MATCHES],
        "match_count": len(matches),
        "window": window,
    }


def write_summary(path, result):
    t = result["ticket"]
    nights = len(result["window"])
    with_report = sum(1 for w in result["window"] if w.get("report_found"))
    lines = ["## Flake autopilot, ticket mode", "", f"- Ticket: [{t['id']}]({t['url']}) {t['title']} ({(t.get('state') or {}).get('name', '')})"]
    looked = ", ".join(f"`{c['text']}` ({c['kind']})" for c in result["candidates"][:8]) or "nothing usable in the ticket text"
    lines.append(f"- Looked for: {looked}")
    if result["status"] == "one":
        lines.append(f"- Found one spec, by its {result['matched_by']}")
        if not result["spec"]["in_latest"]:
            missing = sum(1 for s in result["spec"]["history"] if s in ("absent", "no-report"))
            lines.append(f"- The spec is absent from the newest report and from {missing} of the {nights} nightlies; the next step decides whether it is gone")
    elif result["status"] == "many":
        lines.append(f"- Found {result['match_count']} candidate specs, by {result['matched_by']}; the ticket does not say which one")
    else:
        lines.append(f"- No spec of the last {nights} nightlies matches the ticket")
    if with_report < nights:
        lines.append(f"- Reports read: {with_report} of {nights} nightlies (the rest have no report or an expired one)")
    if result["matches"]:
        lines += ["", f"| Spec | How | Last {nights} runs (newest first) | Failed / passed | Last failure |", "| --- | --- | --- | --- | --- |"]
        for m in result["matches"]:
            last = f"[{m['last_failed']['run_id']}]({m['last_failed']['url']}) {m['last_failed']['created_at'][:10]}" if m["last_failed"] else "none in the window"
            lines.append(f"| {m['full_name']} | {m['how']} | `{history_marks(m['history'])}` | {m['fails_in_window']} / {m['passes_in_window']} | {last} |")
        lines += ["", "✓ passed, ✗ failed, – skipped, · no data (the spec was absent from the run or the run has no report)"]
    with open(path, "a") as f:
        f.write("\n".join(lines) + "\n")


def write_outputs(path, result):
    write_output(path, "ticket-found", "true")
    write_output(path, "spec-status", result["status"])
    write_output(path, "spec-name", result["spec"]["full_name"] if result["spec"] else "")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="loft-sh/loft-enterprise")
    ap.add_argument("--workflow", default=setting("NIGHTLY_WORKFLOW_FILE", "e2e-ginkgo-nightly.yaml"))
    ap.add_argument("--runs", type=int, default=30)
    ap.add_argument("--issue-id", help="the ticket, for example ENGQA-1392; read from Linear as the QA Bot, or with LINEAR_TOKEN")
    ap.add_argument("--requester", default="", help="Linear user id of the person who asked, kept for the answer")
    ap.add_argument("--ticket-json", help="a ticket already read, instead of Linear")
    ap.add_argument("--catalog", help="a catalog already built, instead of the nightly reports")
    ap.add_argument("--out", required=True)
    ap.add_argument("--github-output")
    ap.add_argument("--summary")
    args = ap.parse_args()

    if args.ticket_json:
        with open(args.ticket_json) as f:
            ticket = json.load(f)
    else:
        if not args.issue_id or not ISSUE_ID.match(args.issue_id):
            print(f"::error::issue-id must look like ENGQA-1392, got '{args.issue_id}'", file=sys.stderr)
            return 1
        try:
            token = linear_token(os.environ)
            if not token:
                print("::error::neither QA_BOT_CLIENT_SECRET nor LINEAR_TOKEN is set; the ticket cannot be read", file=sys.stderr)
                return 1
            ticket = read_ticket(args.issue_id, token)
        except (RuntimeError, OSError) as e:
            print(f"::error::could not read {args.issue_id}: {e}", file=sys.stderr)
            return 1
    ticket["requester"] = args.requester

    if args.catalog:
        with open(args.catalog) as f:
            catalog = json.load(f)
    else:
        catalog = fetch_catalog(args.repo, args.workflow, args.runs)

    if not any(w.get("report_found") for w in catalog.get("window") or []):
        print(f"::error::none of the last {len(catalog.get('window') or [])} nightlies had a readable report; the ticket cannot be checked", file=sys.stderr)
        return 1
    result = resolve(ticket, catalog)
    result["repo"], result["workflow"] = args.repo, args.workflow
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w") as f:
        json.dump(result, f, indent=2)
    if args.github_output:
        write_outputs(args.github_output, result)
    if args.summary:
        write_summary(args.summary, result)
    print(f"wrote {args.out}: {ticket['id']} -> {result['status']} ({result['match_count']} matches by {result['matched_by'] or 'nothing'})", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
