#!/usr/bin/env python3
"""Group the failed specs of one nightly run by feature label and pick the groups the flake fixer gets.
Stops on a suite failure, no failures or too many; skips a group an open PR already names; caps the count."""

import argparse
import json
import re
import sys

from collect_nightly import FAIL_STATES, MIN_HISTORY, gh_api, setting, write_output

# Run tiers and environment labels never decide a group.
IGNORED_LABELS = {"pr", "nightly", "core", "non-default", "experimental", "managementv1"}
IGNORED_PREFIXES = ("hyperscaler:", "deployment:", "postgresql:", "mysql:", "mariadb:", "prerelease")
BOT_LOGIN = "vcluster-qa-bot"
BOT_BRANCH_PREFIX = "flake-fixer/"
BOT_LOGINS = frozenset({f"{BOT_LOGIN}[bot]", f"app/{BOT_LOGIN}"})


def is_bot(login):
    """True for the QA app's own login, exactly as the REST API (`vcluster-qa-bot[bot]`) or `gh pr view`
    (`app/vcluster-qa-bot`) spells it; the bare name is a different GitHub login, and so is one that contains it."""
    return (login or "") in BOT_LOGINS


def ignored():
    """The labels and label prefixes that never decide a group: the tiers and environments above, and the repository's
    own, comma-separated in `FLAKE_AUTOPILOT_IGNORED_LABELS` and `FLAKE_AUTOPILOT_IGNORED_LABEL_PREFIXES`."""
    labels = IGNORED_LABELS | {s.strip() for s in setting("IGNORED_LABELS", "").split(",") if s.strip()}
    prefixes = IGNORED_PREFIXES + tuple(s.strip() for s in setting("IGNORED_LABEL_PREFIXES", "").split(",") if s.strip())
    return labels, prefixes
MESSAGE_LIMIT = 2000
MAX_OPEN_PRS = 5
TRUNCATED = "\n[truncated]"


def open_prs(repo):
    """Every open PR, page by page (the repository has well over 100)."""
    prs, page = [], 1
    while True:
        batch = gh_api(f"repos/{repo}/pulls?state=open&per_page=100&page={page}")
        prs += [{"number": p["number"], "url": p["html_url"], "title": p["title"], "body": p.get("body") or "",
                 "branch": (p.get("head") or {}).get("ref") or "", "author": (p.get("user") or {}).get("login") or ""} for p in batch]
        if len(batch) < 100:
            return prs
        page += 1


def group_label(labels, name="", file=""):
    """The group a failed spec belongs to: its `feature:` label, else a keyed label, else a bare one. Among several of
    a kind, the one the spec's name or file names wins, so a spec that carries another integration's label next to
    its own is grouped, and later verified, under its own."""
    ignored_labels, ignored_prefixes = ignored()
    candidates = [
        lab for lab in labels
        if lab not in ignored_labels and not lab.startswith(ignored_prefixes)
    ]
    if not candidates:
        return "unlabeled"
    text = re.sub(r"[-_/.]", " ", f"{name} {file}".lower())

    def value(lab):
        return re.sub(r"[-_]", " ", lab.split(":", 1)[1].strip().lower())

    def first(labs):
        named = sorted((lab for lab in labs if value(lab) in text), key=lambda lab: (-len(value(lab)), lab))
        return (named or sorted(labs))[0]
    features = [lab for lab in candidates if lab.startswith("feature:")]
    if features:
        return first(features)
    keyed = [lab for lab in candidates if ":" in lab]
    if keyed:
        return first(keyed)
    return sorted(candidates)[0]


def ginkgo_filter(label):
    """The label filter `/test-e2e` and e2e-ginkgo.yaml accept for this group."""
    if label == "unlabeled":
        return ""
    if ":" in label:
        key, value = label.split(":", 1)
        return f"{key.strip()}: containsAny {value.strip()}"
    return label


RERUNS_BY_VERDICT = {"new": 2, "broken": 2, "flaky": 0}


def rerun_plan(specs):
    """How many fresh-cluster reruns the group needs, from what the history already proves.
    Thin history counts as `new`; the group takes the largest need among its specs."""
    need, reason = 0, "history shows the failure is intermittent"
    for s in specs:
        with_data = [st for st in s.get("history", []) if st == "passed" or st in FAIL_STATES]
        verdict = s.get("category") if len(with_data) >= MIN_HISTORY else "new"
        n = RERUNS_BY_VERDICT.get(verdict, 2)
        if n > need:
            need = n
            reason = {"new": "no evidence yet: first failure in the window or too little history",
                      "broken": "history shows it failing in a row; two runs at this commit say whether it still does"}[verdict]
    return need, reason


SPEC_SECTION = re.compile(r"^##[ \t]+Spec[ \t]*$(.*?)(?=^##[ \t]|\Z)", re.M | re.S)


def own_spec_text(body):
    """Where a PR says which spec it is for: the bot's `## Spec` section, else the whole body. A bot PR's verification
    section names every spec that failed in its feature runs, and those are not its own."""
    m = SPEC_SECTION.search((body or "").replace("\r\n", "\n"))
    return m.group(1) if m else (body or "")


FENCE = re.compile(r"(`{3,}|~{3,})(.*)$")
LIST_MARKER = re.compile(r"([-*+]|(\d{1,9})[.)])(?: +|$)")
BREAK = re.compile(r"([-*_])(?:[ \t]*\1){2,}[ \t]*$")
HEADING = re.compile(r"#{1,6}(?:[ \t]|$)")
UNDERLINE = re.compile(r"(?:=+|-+)[ \t]*$")
INLINE_COMMENT = re.compile(r"<!--(?:(?!\n[ \t]*\n).)*?-->", re.S)  # a comment inside a paragraph, however many lines it runs on


def own_words(text):
    """The text as GitHub shows it, without quotes (`> ...` and the lines a quoted paragraph runs on to), fenced or
    indented code blocks and HTML comments, where an example or a pasted report can name a spec the pull request is not
    about. Lists, thematic breaks, headings and indentation follow GitHub's Markdown rules, so a block ends where GitHub
    ends it. Raw HTML such as `<details>` is read as plain lines. A comment after visible text, `done <!-- Fixes X -->`,
    goes too, also when it runs on to the next lines of its paragraph; one that never closes in its paragraph is text."""
    kept, fence, inside, items, para, quoted, empty, comment = [], "", 0, [], False, False, None, False
    for line in (text or "").replace("\r\n", "\n").split("\n"):
        flat = line.expandtabs(4)
        rest = flat.lstrip(" ")
        col = len(flat) - len(rest)
        if fence and (not rest or col >= inside):
            m = FENCE.match(rest)
            if m and col - inside < 4 and m.group(1)[0] == fence[0] and len(m.group(1)) >= len(fence) and not m.group(2).strip():
                fence = ""
            continue
        if comment:
            comment = "-->" not in line
            continue
        if not rest:
            items = [c for c in items if c != empty or col >= c]
            kept.append(line)
            para, quoted, empty = False, False, None
            continue
        fence, marked, opened, empty = "", False, [c for c in items if c <= col], None
        base = opened[-1] if opened else 0
        while col - base < 4 and not BREAK.match(rest) and (m := LIST_MARKER.match(rest)):
            bare = m.end() == len(rest)
            if para and not quoted and not marked and opened == items and (bare or (m.group(2) and int(m.group(2)) != 1)):
                break
            start, gap, rest = col + len(m.group(1)), m.end() - len(m.group(1)), rest[m.end():]
            base, col, marked = start + (gap if rest and gap < 5 else 1), start + gap, True
            opened, empty = opened + [base], (base if bare else None)
        near = col - base < 4
        f = near and FENCE.match(rest)
        f = f if f and not (f.group(1)[0] == "`" and "`" in f.group(2)) else None
        quote, rule, heading = near and rest.startswith(">"), near and BREAK.match(rest), near and HEADING.match(rest)
        note = near and rest.startswith("<!--")
        if para and not (marked or f or quote or rule or heading or note):
            if not quoted:
                kept.append(line)
                para = not (near and opened == items and UNDERLINE.match(rest))
            continue
        items, carried, para, quoted = opened, para and quoted, False, False
        if note:
            comment = "-->" not in rest[4:]
        elif f:
            fence, inside = f.group(1), base
        elif quote:
            inner = rest
            while inner.lstrip(" ").startswith(">"):
                inner = inner.lstrip(" ")[1:]
                inner = inner[1:] if inner.startswith(" ") else inner
            inner, code = inner.lstrip(" "), inner.startswith("    ") and not carried
            while not carried and (m := LIST_MARKER.match(inner)):
                inner = inner[m.end():]
            para = quoted = bool(inner) and not code and not (FENCE.match(inner) or BREAK.match(inner) or HEADING.match(inner))
        elif near or not rest:
            kept.append(line)
            para = bool(rest) and not (rule or heading)
    return INLINE_COMMENT.sub(" ", "\n".join(kept))


def fixer_pr(pr):
    """The flake fixer's own PR: opened by the bot from a `flake-fixer/` branch."""
    return BOT_LOGIN in str(pr.get("author") or "") and str(pr.get("branch") or "").startswith(BOT_BRANCH_PREFIX)


def pr_names_spec(pr, full_name):
    """Whether the PR is about the spec, in its own words: the title, and the fixer's `## Spec` section or any other
    PR's whole body. A quote or a code block does not count."""
    body = own_words(pr.get("body"))
    return names_spec(own_words(pr.get("title")) + "\n" + (own_spec_text(body) if fixer_pr(pr) else body), full_name)


NODE_MARKER = re.compile(r"\[(?:It|(?:Just|Synchronized|Report)?(?:Before|After)(?:All|Each|Suite)|DeferCleanup[^\]]*)\]")
ARROW_JOIN = re.compile(r"`[ \t]*(?:→|->|>)[ \t]*`")


def plain(text):
    """Text with Ginkgo's node markers and the arrow joins between backticked nodes taken out, so a ticket that writes
    `Container [It] leaf`, or `` `Container` → `[It] leaf` ``, carries the spec's name as the report prints it."""
    text = NODE_MARKER.sub(" ", ARROW_JOIN.sub(" ", (text or "").replace("\r\n", "\n")))
    return re.sub(r"[ \t]+", " ", text)


def names_spec(body, full_name):
    """True when the text carries the whole spec name: in backticks or quotes, or ending a line (punctuation
    allowed), so `X creates the cluster` does not match a PR about `X creates the cluster with a proxy`
    or `X creates the cluster, with a proxy`. Ginkgo's node markers and arrow joins do not count as words."""
    pattern = r"(?:^|[\s`\"'(])" + re.escape(plain(full_name).strip()) + r"(?=[`\"')]|[.,;:!?]?[ \t]*(?:\n|$))"
    return re.search(pattern, plain(body)) is not None


def spec_for_agent(f):
    message = f.get("failure_message") or ""
    if len(message) > MESSAGE_LIMIT:
        message = message[:MESSAGE_LIMIT] + TRUNCATED
    return {
        "full_name": f["full_name"],
        "leaf": f.get("leaf", ""),
        "containers": f.get("containers", []),
        "suite": f.get("suite", ""),
        "container_specs": f.get("container_specs", []),
        "labels": f.get("labels", []),
        "file": f.get("file"),
        "line": f.get("line"),
        "failure_file": f.get("failure_file"),
        "failure_line": f.get("failure_line"),
        "failure_message": message,
        "state": f.get("state"),
        "num_attempts": f.get("num_attempts"),
        "parallel_process": f.get("parallel_process"),
        "category": f.get("category"),
        "history": f.get("history", []),
        "streak": f.get("streak"),
        "fails_in_window": f.get("fails_in_window"),
        "passes_in_window": f.get("passes_in_window"),
        "last_pass_before_streak": f.get("last_pass_before_streak"),
        "neighbours": f.get("neighbours", []),
    }


def select(nightly, prs, max_groups, max_specs):
    latest = nightly.get("latest_run") or {}
    failures = nightly.get("failures") or []
    result = {"run": latest, "selected": [], "skipped": [], "stop_reason": ""}

    if latest.get("special_failure_reasons"):
        result["stop_reason"] = "suite-failure: " + "; ".join(latest["special_failure_reasons"])
        return result
    if not failures:
        result["stop_reason"] = "no-failures"
        return result
    if len(failures) > max_specs:
        result["stop_reason"] = f"too-many-failures: {len(failures)} specs failed, limit {max_specs}"
        return result

    groups = {}
    for f in failures:
        label = group_label(f.get("labels", []), f.get("full_name", ""), f.get("file") or "")
        groups.setdefault(label, []).append(spec_for_agent(f))

    ordered = sorted(groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    release = bool(latest.get("release"))
    if release:  # triage only: every failed spec gets its own answer and its own line in the report
        ordered = [(label, [s]) for label, specs in ordered for s in specs]
        max_groups = max_specs
    for label, specs in ordered:
        own = specs[0]["full_name"] if release else ""
        # A spec an open PR names is already in flight: it leaves the group, the rest of the group goes on.
        # A release run still triages it, the open PRs go along as context: one may be about another failure of the spec.
        covered = []
        for s in list(specs):
            named = [pr for pr in prs if pr_names_spec(pr, s["full_name"])]
            if named and release:
                s["open_prs"] = [{"number": pr["number"], "url": pr["url"], "title": pr["title"]} for pr in named[:MAX_OPEN_PRS]]
            elif named:
                covered.append({"full_name": s["full_name"], "pr": named[0]["number"], "pr_url": named[0]["url"]})
                specs.remove(s)
        reruns, why = rerun_plan(specs) if specs else (0, "")
        if label == "unlabeled":
            reruns, why = 0, "no label filter to rerun with: the specs carry only tier or environment labels"
        if release:
            reruns, why = 0, "a release run gets no reruns"
        entry = {"label": label, "filter": ginkgo_filter(label), "reruns": reruns, "rerun_reason": why, "specs": specs,
                 "covered": covered, **({"spec": own} if release else {})}
        if not specs:
            entry["skipped"] = f"open PR #{covered[0]['pr']}"
            entry["pr_url"] = covered[0]["pr_url"]
            result["skipped"].append(entry)
        elif len(result["selected"]) >= max_groups:
            entry["skipped"] = "cap reached"
            result["skipped"].append(entry)
        else:
            result["selected"].append(entry)
    return result


def history_marks(history):
    marks = {"passed": "✓", "skipped": "–", "pending": "–", "absent": "·", "no-report": "·"}
    return "".join(marks.get(s, "✗") for s in history)


def write_summary(path, result):
    lines = ["", "### Failed specs"]
    if result["stop_reason"]:
        lines.append(f"- Stopped: `{result['stop_reason']}`")
    if result["run"].get("suites_not_run"):
        lines.append(f"- Suites not run: {', '.join(result['run']['suites_not_run'])} (Ginkgo stopped after the first failing suite, so their specs have no result)")
    for key, title in (("selected", "Selected for the flake fixer"), ("skipped", "Skipped")):
        if not result[key]:
            continue
        lines += ["", f"**{title}**", "", "| Group | Spec | Verdict | Last runs (newest first) | Reruns | Note |", "| --- | --- | --- | --- | --- | --- |"]
        for g in result[key]:
            for s in g["specs"]:
                note = g.get("skipped", "")
                if g.get("pr_url"):
                    note = f"[{note}]({g['pr_url']})"
                lines.append(f"| `{g['label']}` | {s['full_name']} | {s['category']} | `{history_marks(s['history'])}` | {g['reruns']} | {note} |")
            for c in g.get("covered", []):
                lines.append(f"| `{g['label']}` | {c['full_name']} | | | | [open PR #{c['pr']}]({c['pr_url']}) |")
    if result["selected"] or result["skipped"]:
        lines += ["", "✓ passed, ✗ failed, – skipped, · no data (the spec was absent from the run or the run has no report)"]
    with open(path, "a") as f:
        f.write("\n".join(lines) + "\n")


def write_outputs(path, result):
    write_output(path, "group-count", str(len(result["selected"])))
    write_output(path, "stop-reason", result["stop_reason"])
    write_output(path, "groups", json.dumps(result["selected"], separators=(",", ":")))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="loft-sh/loft-enterprise")
    ap.add_argument("--nightly", required=True, help="JSON written by collect_nightly.py")
    ap.add_argument("--out", required=True, help="groups.json to write")
    ap.add_argument("--open-prs", help="JSON list of open PRs to check instead of asking GitHub")
    ap.add_argument("--max-groups", type=int, default=5)
    ap.add_argument("--max-specs", type=int, default=8)
    ap.add_argument("--github-output")
    ap.add_argument("--summary")
    args = ap.parse_args()

    with open(args.nightly) as f:
        nightly = json.load(f)
    if args.open_prs:
        with open(args.open_prs) as f:
            prs = json.load(f)
    else:
        prs = open_prs(args.repo)

    result = select(nightly, prs, args.max_groups, args.max_specs)
    with open(args.out, "w") as f:
        json.dump(result, f, indent=2)
    if args.github_output:
        write_outputs(args.github_output, result)
    if args.summary:
        write_summary(args.summary, result)
    print(
        f"wrote {args.out}: {len(result['selected'])} selected, {len(result['skipped'])} skipped"
        + (f", stopped: {result['stop_reason']}" if result["stop_reason"] else ""),
        file=sys.stderr,
    )


if __name__ == "__main__":
    main()
