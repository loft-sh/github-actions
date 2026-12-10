#!/usr/bin/env python3
"""Ticket mode, once the spec is found: say whether the ticket still holds and build the one group the pipeline runs.
A spec that failed in the window takes the normal path from its last failing nightly. A quiet one gets evidence runs
at main's head, and so do all the specs of a ticket that fits several when none of them failed. A spec whose text left its file, and the reports, is gone. A merged PR that names it and nightlies
that passed since mean it is fixed."""

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import urllib.parse

from collect_nightly import DOWNLOAD_ERRORS, download_platform_image, FAIL_STATES, failure_entry, fetch_reports, fetch_run, gh_api, platform_image_of, platform_image_read, run_jobs, setting, write_output
from rerun_specs import optional_inputs
from select_groups import BOT_LOGIN, fixer_pr, ginkgo_filter, group_label, history_marks, open_prs, own_words, pr_names_spec, select, spec_for_agent
from verify_fix import pr_files

GONE_NIGHTS = 3
EVIDENCE_RUNS = 2
EVIDENCE_REPEAT = 1
MIN_PASSES_SINCE_FIX = 3
MIN_PASSES_ON_A_GUESS = 10
EVIDENCE_REASON = "no failure in the window: {runs} runs at main's head, {passes} passes each, say whether it still fails"
REPO_MARKS = {name: rf"https?://github\.com/loft-sh/{name}/" for name in ("loft-enterprise", "vcluster", "vcluster-pro")}
RUN_URL = re.compile(r"github\.com/([\w.-]+/[\w.-]+)/actions/runs/")
OSS_TEST_PATH = re.compile(r"(?<![\w/])test/e2e_")


def other_repository_run(text, repo):
    """Whether the ticket points at another repository's run: a run URL of one, or the OSS repository's `test/e2e_`
    path from anywhere but the vcluster repositories."""
    if any(m.group(1).lower() != repo.lower() for m in RUN_URL.finditer(text)):
        return True
    return OSS_TEST_PATH.search(text) is not None and repo.rsplit("/", 1)[-1].lower() not in ("vcluster", "vcluster-pro")


def mentions_other_repository(text, repo):
    """Whether the ticket links to one of the other repositories the autopilot knows, for a ticket that names no spec
    here. Only a GitHub link counts: a local path that contains a repository's name, such as vcluster-pro's staged OSS
    tree under `staging/github.com/loft-sh/vcluster/`, is this repository's."""
    marks = [p for name, p in REPO_MARKS.items() if name != repo.rsplit("/", 1)[-1].lower()]
    return bool(marks) and re.search("(?i)" + "|".join(marks), text) is not None


def not_covered(repo):
    return {"verdict": "not-covered", "reason": f"the ticket is about another repository's tests; only the {repo} nightly is covered"}


PR_STATUS = re.compile(r"\A\s*<!-- flake-autopilot-status -->\s*>[^\n]*?\*\*Status:\*\*(.*?)<!-- /flake-autopilot-status -->", re.S)
MAX_STATUS_CHARS = 300
MAX_QUIET_MATCHES = 8
NOT_RUNNING = {"pending": "pending, marked not to run (`PIt`, `PDescribe` or `Pending`)", "skipped": "skipped, left out by the nightly's label filter or a `Skip`"}


def absent_lately(spec, window, nights=GONE_NIGHTS):
    """Absent from every one of the last `nights` nightlies that had a report."""
    with_report = [i for i, w in enumerate(window) if w.get("report_found")][:nights]
    return bool(with_report) and all(spec["history"][i] == "absent" for i in with_report)


def leaf_literals(spec, root):
    """How often the spec's leaf text appears as a Go string literal in its file at the checkout; -1 without the file."""
    if not spec.get("file") or not os.path.isfile(os.path.join(root, spec["file"])):
        return -1
    with open(os.path.join(root, spec["file"]), errors="replace") as f:
        return f.read().count(json.dumps(spec.get("leaf") or "")) if spec.get("leaf") else 0


def was_literal(repo, spec):
    """Whether the spec's leaf text was a Go string literal in its file at the commit of the last nightly that ran
    it. A leaf built at runtime never is, so its absence from the file today says nothing; unreadable counts as no."""
    sha = (spec.get("last_ran") or {}).get("head_sha")
    if not (repo and sha and spec.get("file") and spec.get("leaf")):
        return False
    try:
        data = gh_api(f"repos/{repo}/contents/{urllib.parse.quote(spec['file'])}?ref={sha}")
        text = base64.b64decode(data.get("content") or "").decode("utf-8", errors="replace")
    except (subprocess.CalledProcessError, ValueError, AttributeError) as e:
        print(f"::warning::`{spec['file']}` at {sha[:12]} could not be read, the spec is not called gone on its text: {e}", file=sys.stderr)
        return False
    return json.dumps(spec["leaf"]) in text


def gone_reason(spec, window, root, repo=""):
    """Why the spec counts as gone, or "". Absent from the last report nights, and then: its file left main, or
    the other specs of its file still ran while it did not (removed or renamed, whatever its text looks like), or,
    with no sibling to compare, its text is no longer a literal in the file and was one when it last ran."""
    if not absent_lately(spec, window):
        return ""
    nights = f"not in the last {GONE_NIGHTS} nightly reports"
    literals = leaf_literals(spec, root)
    if literals < 0:
        return f"{nights} and its file `{spec.get('file')}` is not at main's head"
    if spec.get("file_live", 0) > 0:
        return f"{nights} while {spec['file_live']} other spec(s) of `{spec['file']}` ran in the newest one: removed or renamed"
    if literals == 0 and was_literal(repo, spec):
        return f"{nights} and its text is not in `{spec['file']}` at main's head"
    return ""


def closes_ticket(text, ticket_id):
    """A closing line for exactly this ticket: `Fixes ENGQA-1392`, `Closes [ENGQA-1392](...)`; a mention is not a fix."""
    return re.search(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+\[?" + re.escape(ticket_id) + r"\b", text) is not None


def pr_closes_ticket(pr, ticket_id):
    """`closes_ticket` on the PR's own words, its title and its body read apart, as GitHub renders each."""
    return closes_ticket(own_words(pr.get("title")) + "\n" + own_words(pr.get("body")), ticket_id)


def pr_status(pr):
    """What the status line on top of the bot's own fix PR says, for example that it needs a person; "" for any
    other PR, whose body a person wrote."""
    if not fixer_pr(pr):
        return ""
    m = PR_STATUS.match((pr.get("body") or "").replace("\r\n", "\n"))
    return " ".join(m.group(1).split())[:MAX_STATUS_CHARS] if m else ""


def changes_code(repo, number):
    """True when the pull request changes a file outside `.github/`, a renamed file's old path included; False when it
    changes only CI files, or when its files could not be read."""
    try:
        return any(not f.startswith(".github/") for f in pr_files(repo, number))
    except (RuntimeError, subprocess.CalledProcessError, ValueError, KeyError, TypeError) as e:
        print(f"::warning::could not read the files of PR #{number}, it does not count as a fix: {e}", file=sys.stderr)
        return False


def head_branch(repo, number):
    """The PR's branch, or None when it cannot be read."""
    try:
        return (gh_api(f"repos/{repo}/pulls/{number}").get("head") or {}).get("ref") or ""
    except (subprocess.CalledProcessError, ValueError, AttributeError) as e:
        print(f"::warning::could not read the branch of PR #{number}, it does not count as a fix: {e}", file=sys.stderr)
        return None


def merged_names_spec(repo, pr, full_name):
    """`pr_names_spec` for a merged PR from the search, which carries no branch. Only a PR the bot opened needs it, to
    tell whether its `## Spec` section is the part that counts; one whose branch cannot be read does not count."""
    named = pr_names_spec(pr, full_name)
    if not named or BOT_LOGIN not in pr["author"]:
        return named
    branch = head_branch(repo, pr["number"])
    return branch is not None and pr_names_spec(dict(pr, branch=branch), full_name)


def merged_fixes(repo, ticket_id, *specs):
    """Merged PRs that close the ticket, or that name one of the specs whole in their own words (in the fixer's PR, its
    `## Spec` section) and change a file outside `.github/`, by the search index, confirmed on their title, body and
    files. One search for the ticket and one for each distinct spec text."""
    found, checked = {}, set()
    for term in dict.fromkeys([ticket_id] + [spec.get("leaf") or spec["full_name"] for spec in specs]):
        query = urllib.parse.quote(f'repo:{repo} is:pr is:merged "{term}"', safe="")
        try:
            data = gh_api(f"search/issues?q={query}&per_page=20")
        except (subprocess.CalledProcessError, ValueError) as e:
            print(f"::warning::search for merged PRs naming {term!r} failed: {e}", file=sys.stderr)
            continue
        for item in data.get("items") or []:
            if item["number"] in checked:
                continue
            checked.add(item["number"])
            pr = {"number": item["number"], "title": item.get("title") or "", "body": item.get("body") or "", "author": (item.get("user") or {}).get("login") or "", "branch": ""}
            if pr_closes_ticket(pr, ticket_id) or (any(merged_names_spec(repo, pr, spec["full_name"]) for spec in specs) and changes_code(repo, item["number"])):
                found[item["number"]] = {"number": item["number"], "url": item.get("html_url"), "title": item.get("title"),
                                         "merged_at": (item.get("pull_request") or {}).get("merged_at") or ""}
    return sorted(found.values(), key=lambda p: p["merged_at"], reverse=True)


def states_since(spec, window, merged_at):
    """The spec's state in each nightly created after `merged_at`, newest first."""
    return [s for s, w in zip(spec["history"], window) if w.get("created_at", "") > merged_at]


def nights_since(spec, window, merged_at):
    """(failures, passes) of the spec in the nightlies created after `merged_at`."""
    after = states_since(spec, window, merged_at)
    return sum(1 for s in after if s in FAIL_STATES), sum(1 for s in after if s == "passed")


def fixed_verdict(spec, window, pr, how="names it", every=False, passes=MIN_PASSES_SINCE_FIX):
    """The `fixed` verdict for a merged pull request the spec has held since: no failure in the nightlies after the
    merge and at least `passes` passes. With `every`, each of those nightlies has to be a recorded pass: a night that
    skipped the spec, or has no report, is no evidence that the fix holds. None when the nightlies do not say that
    yet."""
    failed, passed = nights_since(spec, window, pr["merged_at"])
    if failed or passed < passes or (every and passed != len(states_since(spec, window, pr["merged_at"]))):
        return None
    return {"verdict": "fixed", "reason": f"merged PR #{pr['number']} {how} and it passed {passed} nightlies since", "pr": dict(pr, passed_since=passed)}


def quiet_matches(matches, window):
    """The specs of a ticket that fits several, when evidence runs can answer for all of them at once: no failure in
    the window, a pass in the newest nightly that ran each, still in the latest reports, and one feature filter that
    selects them all. [] otherwise, and the ticket stays ambiguous."""
    if not 1 < len(matches) <= MAX_QUIET_MATCHES:
        return []
    for m in matches:
        newest = next((s for s in m.get("history") or [] if s not in ("absent", "no-report")), None)
        if m.get("fails_in_window") or newest != "passed" or absent_lately(m, window):
            return []
    labels = {group_label(m.get("labels", []), m["full_name"], m.get("file") or "") for m in matches}
    return list(matches) if len(labels) == 1 and ginkgo_filter(labels.pop()) else []


def verdict_of(result, prs, root, repo, fixes=None):
    """The ticket's verdict before any run: not-found, ambiguous, in-flight, gone, fixed, not-running, quiet or active."""
    nights = len(result["window"])
    t = result["ticket"]
    text = (t.get("title") or "") + "\n" + (t.get("description") or "")
    if other_repository_run(text, repo):
        return not_covered(repo)
    if result["status"] == "none":
        if mentions_other_repository(text, repo):
            return not_covered(repo)
        return {"verdict": "not-found", "reason": f"nothing in the ticket names a spec of the last {nights} nightlies"}
    if result["status"] == "many":
        quiet = quiet_matches(result["matches"], result["window"])
        if quiet and any(pr_closes_ticket(p, t["id"]) or any(pr_names_spec(p, m["full_name"]) for m in quiet) for p in prs):
            quiet = []
        if quiet and (merged_fixes(repo, t["id"], *quiet) if fixes is None else fixes):
            quiet = []
        if quiet:
            return {"verdict": "quiet", "reason": f"{len(quiet)} specs match the ticket and none failed in the last {nights} nightlies, so all of them get evidence runs",
                    "matches": [m["full_name"] for m in quiet]}
        out = {"verdict": "ambiguous", "reason": f"{result['match_count']} specs match the ticket, it does not say which one",
               "matches": [m["full_name"] for m in result["matches"]]}
        out.update({key: result[key] for key in ("pick_reason", "pick_guess") if result.get(key)})
        return out
    spec = result["spec"]
    pr = next((p for p in prs if pr_closes_ticket(p, t["id"]) or pr_names_spec(p, spec["full_name"])), None)
    if pr:
        status = pr_status(pr)
        return {"verdict": "in-flight", "reason": f"open PR #{pr['number']} already closes the ticket or names the spec",
                "pr": dict({"number": pr["number"], "url": pr["url"], "title": pr["title"]}, **({"status": status} if status else {}))}
    why = gone_reason(spec, result["window"], root, repo)
    if why:
        return {"verdict": "gone", "reason": why}
    fixes = merged_fixes(repo, result["ticket"]["id"], spec) if fixes is None else fixes
    attempted = None
    if fixes:
        latest = fixes[0]
        fixed = fixed_verdict(spec, result["window"], latest)
        if fixed:
            return fixed
        failed, passed = nights_since(spec, result["window"], latest["merged_at"])
        attempted = dict(latest, failed_since=failed, passed_since=passed)
    newest = next((s for s in spec["history"] if s not in ("absent", "no-report")), None)
    if spec["fails_in_window"] == 0 and newest in NOT_RUNNING:
        out = {"verdict": "not-running", "reason": f"the nightly does not run it: the newest nightly that has it, {spec['last_ran']['created_at'][:10]}, "
                                                   f"reports it {NOT_RUNNING[newest]}; {spec['passes_in_window']} passes in the last {nights} nightlies"}
    elif spec["fails_in_window"] == 0:
        out = {"verdict": "quiet", "reason": f"no failure in the last {nights} nightlies, {spec['passes_in_window']} passes"}
    else:
        last = spec["last_failed"]
        out = {"verdict": "active", "reason": f"failed {spec['fails_in_window']} of the last {nights} nightlies, last on {last['created_at'][:10]}"}
    if attempted:
        out["attempted_fix"] = attempted
    return out


def quiet_failure(spec):
    """The resolved spec in the shape of a failure entry, so the group builder and the rerun script read it as one."""
    return {
        "full_name": spec["full_name"], "leaf": spec.get("leaf", ""), "containers": spec.get("containers", []),
        "suite": spec.get("suite", ""), "container_specs": spec.get("container_specs") or [spec["full_name"]],
        "labels": spec.get("labels", []), "file": spec.get("file"), "line": spec.get("line"),
        "failure_file": None, "failure_line": None, "failure_message": "", "state": spec["history"][0] if spec.get("history") else "absent",
        "num_attempts": None, "parallel_process": None, "category": "quiet", "history": spec.get("history", []),
        "streak": 0, "fails_in_window": 0, "passes_in_window": spec.get("passes_in_window", 0),
        "last_pass_before_streak": None, "neighbours": [],
    }


def quiet_group(*specs):
    """One group for the evidence runs: the specs' feature filter, two runs with extra passes."""
    failures = [quiet_failure(s) for s in specs]
    failure = failures[0]
    label = group_label(failure["labels"], failure["full_name"], failure["file"] or "")
    repeat = EVIDENCE_REPEAT if "ginkgo-repeat" in optional_inputs() else 0  # a repository whose e2e workflow cannot repeat gets one pass a run, and the evidence says so
    group = {"label": label, "filter": ginkgo_filter(label), "reruns": EVIDENCE_RUNS, "repeat": repeat,
             "rerun_reason": EVIDENCE_REASON.format(runs=EVIDENCE_RUNS, passes=repeat + 1),
             "specs": [spec_for_agent(f) for f in failures], "covered": []}
    if not group["filter"]:
        group["reruns"], group["repeat"] = 0, 0
        group["rerun_reason"] = "no label filter to run it with: the spec carries only tier or environment labels"
    return group


NO_PLATFORM_IMAGE = "the nightly recorded no Platform build, so evidence runs on the default release would not test the same build"


def platform_image_for(repo, run_id):
    """The Platform image that nightly tested, so the reruns install the same build: the one read with its report,
    else the sidecar alone; "" with a warning when it cannot be read, and the reruns take the default release."""
    if platform_image_read(repo, run_id):
        return platform_image_of(repo, run_id)
    try:
        return download_platform_image(repo, run_id)
    except DOWNLOAD_ERRORS as e:
        print(f"::warning::the Platform image of run {run_id} could not be read, the reruns install the default Platform release: {e}", file=sys.stderr)
        return ""


def active_nightly(repo, workflow, result, spec):
    """nightly.json as the run mode writes it, for the spec's last failing nightly and that one spec."""
    run_id = spec["last_failed"]["run_id"]
    idx = next(i for i, w in enumerate(result["window"]) if w["run_id"] == run_id)
    window, history = result["window"][idx:], spec["history"][idx:]
    run = fetch_run(repo, run_id)
    run["jobs"] = run_jobs(repo, run_id)
    parsed = fetch_reports(repo, [run])[0]
    run["platform_image"] = platform_image_for(repo, run_id)
    name = spec["full_name"]
    if parsed and name in parsed["specs"]:
        run.update(report_found=True, suite_succeeded=parsed["suite_succeeded"], special_failure_reasons=parsed["special_failure_reasons"], counts=parsed["counts"])
        failure = failure_entry(name, parsed["specs"][name], parsed["specs"], history, window)
    else:
        run["report_found"] = False
        stand_in = dict(quiet_failure(spec), state=history[0], report_entries=[])
        failure = dict(failure_entry(name, stand_in, {name: stand_in}, history, window), container_specs=stand_in["container_specs"])
    t = result["ticket"]
    ticket = {"id": t["id"], "url": t.get("url"), "title": t.get("title", ""), "description": t.get("description", "")}
    return {"repo": repo, "workflow": workflow, "latest_run": run, "window": window, "failures": [failure], "rerun_marker": t["id"].lower(), "ticket": ticket}


def quiet_nightly(repo, workflow, result, head_sha):
    """A stand-in nightly for the rerun script: main's head to run at, no run id (nothing downstream may read the
    ticket as a GitHub run), the ticket as the rerun marker, and the newest nightly's jobs, so the evidence runs on
    the runner the window ran on."""
    t = result["ticket"]
    newest = next((w for w in result["window"] if w.get("report_found")), None)
    try:
        jobs = run_jobs(repo, newest["run_id"]) if newest else []
    except (subprocess.CalledProcessError, ValueError) as e:
        print(f"::warning::jobs of run {newest['run_id']} could not be read, the evidence runs take the default runner: {e}", file=sys.stderr)
        jobs = []
    run = {"run_id": None, "url": t.get("url"), "created_at": "", "head_sha": head_sha, "conclusion": None, "event": "ticket", "jobs": jobs, "report_found": False,
           "platform_image": platform_image_for(repo, newest["run_id"]) if newest else ""}
    return {"repo": repo, "workflow": workflow, "latest_run": run, "window": result["window"], "failures": [], "rerun_marker": t["id"].lower()}


def build(result, prs, root, repo, workflow, head_sha, fixes=None):
    """The verdict, the nightly.json and the groups the pipeline takes from here."""
    verdict = verdict_of(result, prs, root, repo, fixes)
    groups = {"run": {}, "selected": [], "skipped": [], "stop_reason": "", "ticket": result["ticket"], "spec": result.get("spec"), "verdict": verdict}
    nightly = None
    if verdict["verdict"] == "quiet":
        nightly = quiet_nightly(repo, workflow, result, head_sha)
        groups["selected"].append(quiet_group(*([result["spec"]] if result.get("spec") else result["matches"])))
    elif verdict["verdict"] == "active":
        nightly = active_nightly(repo, workflow, result, result["spec"])
        picked = select(nightly, prs, 1, 8)
        groups.update(selected=picked["selected"], skipped=picked["skipped"], stop_reason=picked["stop_reason"])
        if picked["stop_reason"]:
            verdict["reason"] += f"; the pipeline stops there: {picked['stop_reason']}"
    if nightly and "platform-image" in optional_inputs() and not nightly["latest_run"].get("platform_image"):
        for g in groups["selected"]:
            g["reruns"], g["rerun_reason"] = 0, NO_PLATFORM_IMAGE
            if "repeat" in g:
                g["repeat"] = 0
    if nightly:
        groups["run"] = nightly["latest_run"]
    return verdict, nightly, groups


def write_summary(path, groups, nights):
    v, spec = groups["verdict"], groups.get("spec")
    lines = ["", "### Ticket verdict", "", f"- Verdict: **{v['verdict']}**, {v['reason']}"]
    if v.get("pr"):
        lines.append(f"- PR: [#{v['pr']['number']}]({v['pr']['url']}) {v['pr'].get('title', '')}")
    if v.get("attempted_fix"):
        a = v["attempted_fix"]
        lines.append(f"- Earlier fix: [#{a['number']}]({a['url']}) merged {a['merged_at'][:10]}, since then failed {a['failed_since']} and passed {a['passed_since']} nightlies")
    if v.get("matches"):
        lines += [f"- {m}" for m in v["matches"][:10]]
    if spec:
        lines.append(f"- Spec: {spec['full_name']} `{history_marks(spec['history'])}` (last {nights} nightlies, newest first)")
    for g in groups["selected"]:
        lines.append(f"- Group `{g['label']}`, filter `{g['filter']}`, reruns {g['reruns']}" + (f" with {g['repeat']} extra passes" if g.get("repeat") else "") + f": {g['rerun_reason']}")
    for g in groups["skipped"]:
        lines.append(f"- Group `{g['label']}` skipped: {g.get('skipped', '')}")
    if groups["stop_reason"]:
        lines.append(f"- Stopped: `{groups['stop_reason']}`")
    with open(path, "a") as f:
        f.write("\n".join(lines) + "\n")


def write_outputs(path, groups):
    write_output(path, "verdict", groups["verdict"]["verdict"])
    write_output(path, "group-count", str(len(groups["selected"])))
    write_output(path, "groups", json.dumps(groups["selected"], separators=(",", ":")))
    write_output(path, "stop-reason", groups["stop_reason"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="loft-sh/loft-enterprise")
    ap.add_argument("--workflow", default=setting("NIGHTLY_WORKFLOW_FILE", "e2e-ginkgo-nightly.yaml"))
    ap.add_argument("--ticket", required=True, help="ticket.json from ticket_spec.py")
    ap.add_argument("--head-sha", required=True, help="main's head, where a quiet spec runs again")
    ap.add_argument("--root", default=".", help="the checkout, to see whether the spec's text still exists")
    ap.add_argument("--open-prs", help="JSON list of open PRs instead of asking GitHub")
    ap.add_argument("--merged-fixes", help="JSON list of merged PRs naming the spec instead of searching GitHub")
    ap.add_argument("--out-nightly", required=True)
    ap.add_argument("--out-groups", required=True)
    ap.add_argument("--github-output")
    ap.add_argument("--summary")
    args = ap.parse_args()

    with open(args.ticket) as f:
        result = json.load(f)
    if args.open_prs:
        with open(args.open_prs) as f:
            prs = json.load(f)
    else:
        prs = open_prs(args.repo)
    fixes = None
    if args.merged_fixes:
        with open(args.merged_fixes) as f:
            fixes = json.load(f)
    verdict, nightly, groups = build(result, prs, args.root, args.repo, args.workflow, args.head_sha, fixes)
    with open(args.out_groups, "w") as f:
        json.dump(groups, f, indent=2)
    if nightly:
        with open(args.out_nightly, "w") as f:
            json.dump(nightly, f, indent=2)
    if args.github_output:
        write_outputs(args.github_output, groups)
    if args.summary:
        write_summary(args.summary, groups, len(result["window"]))
    print(f"wrote {args.out_groups}: {result['ticket']['id']} is {verdict['verdict']}, {len(groups['selected'])} group(s)", file=sys.stderr)


if __name__ == "__main__":
    main()
