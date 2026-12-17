#!/usr/bin/env python3
"""Verify the draft PR the flake fixer opened: lint its diff, run its whole feature on fresh clusters at the PR head,
wait for the PR's own checks, then hand the PR to Eng-QA (`--hand-over`), or record what failed so the agent can
revise it."""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timezone

from collect_nightly import DOWNLOAD_ERRORS, FAIL_STATES, download_platform_image, download_report, parse_report, redact, setting, test_roots, write_output
from known_issues import MAX_KEY, failure_core, stamped_specs
from rerun_specs import FIND_MINUTES, dispatch, e2e_workflow, find_runs, gh, gh_api, wait_runs
from select_groups import is_bot
from slack_thread import said

BOT_BRANCH_PREFIX = "flake-fixer/"
CONTAINER_SKIPS = ("Spec skipped because a BeforeAll node failed", "Spec skipped because an earlier spec in an ordered container failed")
BUILD_FAILED_NOTE = "no report, the run failed before the specs"
GREEN = {"success", "skipped", "neutral"}
POLL_SECONDS = 60
READY_GRACE_SECONDS = 90
SECTION_START = "<!-- flake-autopilot-verification -->"
SECTION_END = "<!-- /flake-autopilot-verification -->"
STATUS_START = "<!-- flake-autopilot-status -->"
STATUS_END = "<!-- /flake-autopilot-status -->"
WORKFLOW_URL = "https://github.com/{repo}/actions/workflows/flake-autopilot-verify.yaml"
RUN_ID = re.compile(r"/actions/runs/(\d+)")
JOB_ID = re.compile(r"/job/(\d+)")


def gh_as(token, *args):
    """`gh` with another token: asking a team for a review needs the CI app."""
    out = subprocess.run(["gh", *args], capture_output=True, text=True, env={**os.environ, "GH_TOKEN": token})
    if out.returncode != 0:
        raise RuntimeError(f"gh {' '.join(args[:3])} failed: {out.stderr.strip()[:500]}")
    return out.stdout


def pull_request(repo, number):
    pr = gh_api(f"repos/{repo}/pulls/{number}")
    return {"number": number, "url": pr["html_url"], "branch": pr["head"]["ref"], "sha": pr["head"]["sha"],
            "base_sha": pr["base"]["sha"], "head_repo": (pr["head"].get("repo") or {}).get("full_name", ""),
            "author": (pr.get("user") or {}).get("login", ""),
            "state": pr["state"], "draft": bool(pr.get("draft")), "body": pr.get("body") or ""}


def pr_files(repo, number):
    """Every file of the PR, page by page; a renamed file under both of its names, so a move out of e2e/ is seen."""
    files, page = [], 1
    while True:
        batch = gh_api(f"repos/{repo}/pulls/{number}/files?per_page=100&page={page}")
        files += [n for f in batch for n in (f["filename"], f.get("previous_filename")) if n]
        if len(batch) < 100:
            return files
        page += 1


def skip_reason(repo, pr):
    if pr["state"] != "open":
        return f"PR #{pr['number']} is {pr['state']}"
    if pr["head_repo"] != repo:
        return f"PR #{pr['number']} comes from another repository"
    if not is_bot(pr.get("author")):
        return f"PR #{pr['number']} is by {pr.get('author') or 'an unknown author'}, not the bot"
    if not pr["branch"].startswith(BOT_BRANCH_PREFIX):
        return f"PR #{pr['number']} is not on a `{BOT_BRANCH_PREFIX}` branch"
    if not pr["draft"]:
        return f"PR #{pr['number']} is already out of draft"
    return None


def lint(repo, number, script):
    """The flake lint over the PR's diff: (passed, its lines). It runs here because a label the workflow adds never
    starts the lint workflow on the first head, and a sleep does not need three clusters to be refused."""
    diff = gh("pr", "diff", str(number), "--repo", repo)
    out = subprocess.run(["bash", script], input=diff, capture_output=True, text=True)
    lines = [redact(line) for line in (out.stdout + out.stderr).splitlines() if line.strip()]
    return out.returncode == 0, lines


SPEC_LINE = re.compile(r"^[ \t]*(?:[-*][ \t]+)?`([^`\n]+)`[ \t]*$", re.M)
SPEC_SECTION = re.compile(r"^##[ \t]+Spec[ \t]*$(.*?)(?=^##[ \t]|\Z)", re.M | re.S)
SPEC_FILE = re.compile(r"`((?:[\w.-]+/)*[\w.-]+\.go)(?::(\d+))?`")
SPEC_ERROR = re.compile(r"^[ \t]*(?:[-*][ \t]+)?Error:[ \t]*(.+?)[ \t]*$")
SPEC_INLINE = re.compile(r"`([^`\n]+)`")  # a draft from before the `Error:` line quotes the error in the file line's parenthesis; every phrase in order, so a short path never pairs with the next backtick
NO_SPEC = "the PR body names no spec under `## Spec`, so a feature run cannot prove the fix"
NO_FILTER = "the group has no feature label, so no whole-feature run can be dispatched; run the spec by hand with `/test-e2e`"


MIN_FAILURE_CORE = 24
MIN_TERM_CORE = 12


def same_failure(r, name):
    """True when a fixed spec's BeforeAll failure reads like the nightly failure the PR fixes: the fix is in that
    BeforeAll, so the run is the fix failing and the agent looks, not a lost run dispatched again. Both failures
    need a cause of their own beyond Gomega's wrapping. The digest of the nightly's failure as this function reads it,
    stamped by the workflow, has to be the digest of the whole live failure read the same way: a further cause after
    the same request is another failure, and a stamp without a digest (a bare assertion, or a copy cut before the
    stamp) knows nothing. An `Error:` line from the body has to contain, or be contained by, the live failure. When only
    the stamped search terms are known (a stamp from before the version), every one of them, the last clause
    included, has to be in the failure, and a stamp of the head alone says nothing; otherwise the run is retried."""
    known_source = (r.get("nightly_error") or {}).get(name)
    now = failure_core((r.get("failed") or {}).get(name))
    if len(now) < MIN_FAILURE_CORE:
        return False
    if isinstance(known_source, dict) and "error" in known_source:  # the nightly's failure as this function reads it, stamped by the workflow with its digest
        if len(known_source["error"]) < MIN_FAILURE_CORE or not known_source.get("sha"):
            return False
        return hashlib.sha256(now.encode()).hexdigest() == known_source["sha"]
    if isinstance(known_source, dict):  # the cut first line and the last clause: the head alone is a shared request text, not a cause
        cores = []
        for i, term in enumerate(known_source.get("terms") or []):
            cut = i > 0 and len(term) == MAX_KEY and any(ch.isdigit() for ch in term.rsplit(" ", 1)[-1])  # an old clause cut inside an id; a whole 80-character clause keeps its last word
            core = failure_core(term.rsplit(" ", 1)[0] if cut else term)
            if core in cores or (i and core in cores[0] and (cut or not cores[0].endswith(core))):
                continue  # the head twice, or a clause the cut head already holds, is the head alone; only the uncut clause that ends a whole line stays
            cores.append(core)
        if len(cores) == 1:  # one term is the whole nightly line only when the live failure is exactly that line; a cut head is shorter
            return now == cores[0]
        return len(cores) >= 2 and all(len(c) >= MIN_TERM_CORE and c in now for c in cores)
    known = failure_core(known_source)
    if len(known) < MIN_FAILURE_CORE:
        return False
    return known in now or now in known

def nightly_errors(body):
    """The nightly failure the PR fixes, per spec: the failure the workflow stamped on the body as `failure_core` reads
    it, as `{"error": ..., "cut": ..., "sha": ...}`, the digest empty when it read as nothing or was cut before the stamp
    (the agent's `Error:` summary is not the nightly's words and does not stand in), else the `Error:` line or the quoted error under its name in `## Spec`, else every error term an
    older stamp carries (the first line cut to a phrase, and its last clause), as `{"terms": [...]}`. A BeforeAll
    failure that reads the same is the fix failing, not a lost run."""
    errors = {}
    for s in pr_spec_details(body):
        if "error" in s:
            errors[s["full_name"]] = {"error": s["error"] or "", "cut": bool(s.get("error_cut")), "sha": s.get("error_sha") or ""}
            continue
        if s.get("failure_message"):
            errors[s["full_name"]] = s["failure_message"]
            continue
        terms = [k.get("term") for k in s.get("keys") or [] if isinstance(k, dict) and k.get("kind") == "message" and k.get("term")]
        if terms:
            errors[s["full_name"]] = {"terms": terms}
    return errors


def pr_spec_details(body):
    """The specs the bot's PR body carries under `## Spec`, and nowhere else, so the `## Verify` command is not read as
    a spec: each name on its own backticked line (a path or a sha on such a line has no space and is not a name), then
    the first `.go` path after it and its `Error:` line, so a revision looks the spec up by file and error as the
    nightly did. The hidden block the workflow stamps on the body carries the nightly's own search terms as `keys` and,
    from its version 2, the nightly's failure as `failure_core` reads it as `error`, cut at a cap when `error_cut` says so,
    and the digest of the whole reading as `error_sha`."""
    section = SPEC_SECTION.search((body or "").replace("\r\n", "\n"))
    specs, current = {}, None
    for line in (section.group(1) if section else "").split("\n"):
        m = SPEC_LINE.match(line)
        if m and " " in m.group(1).strip():
            current = specs.setdefault(m.group(1).strip(), {"full_name": m.group(1).strip()})
            continue
        if current is None:
            continue
        f = SPEC_FILE.search(line)
        if f and "file" not in current:
            current["file"] = f.group(1)
            if f.group(2):
                current["line"] = int(f.group(2))
        e = SPEC_ERROR.match(line)
        if e and "failure_message" not in current:
            current["failure_message"] = e.group(1)[:1000]
        elif "failure_message" not in current and not current.get("inline"):
            quoted = next((q for q in SPEC_INLINE.findall(line) if len(q) >= 16 and " " in q.strip() and ".go" not in q), None)
            if quoted:
                current["inline"] = quoted[:1000]
    for s in specs.values():
        inline = s.pop("inline", None)
        if inline and "failure_message" not in s:
            s["failure_message"] = inline
    for s in stamped_specs(body):  # the stamp only adds terms: a spec the body does not name under `## Spec` is not one of the PR's
        cur = specs.get(s["full_name"])
        if cur is None:
            continue
        cur["keys"] = s.get("keys") or []
        if "error" in s:
            cur["error"] = s["error"] or ""
            if s.get("error_cut"):
                cur["error_cut"] = True
            if s.get("error_sha"):
                cur["error_sha"] = s["error_sha"]
        if s.get("file") and "file" not in cur:
            cur["file"] = s["file"]
    return list(specs.values())


def pr_specs(body):
    """The names of the specs under `## Spec`."""
    return [s["full_name"] for s in pr_spec_details(body)]


def report_failures(repo, run_id):
    """From a run's report: the failed specs with their messages, the suite failures, the passed count, a note, the
    state of every spec by name, and each spec's top-level container, the short name a person knows it by."""
    try:
        report = download_report(repo, run_id)
    except DOWNLOAD_ERRORS as e:
        print(f"::warning::report of run {run_id} could not be downloaded: {e}", file=sys.stderr)
        report = None
    if not report:
        return {}, [], 0, "no report", {}, {}, {}, {}
    parsed = parse_report(report)
    failed = {name: sp.get("failure_message", "") for name, sp in parsed["specs"].items() if sp["state"] in FAIL_STATES}
    failed_in = {name: sp.get("failure_node_type") or "" for name, sp in parsed["specs"].items() if sp["state"] in FAIL_STATES}
    passed = sum(1 for sp in parsed["specs"].values() if sp["state"] == "passed")
    states = {name: sp["state"] for name, sp in parsed["specs"].items()}
    short = {name: short_name(name, sp) for name, sp in parsed["specs"].items()}
    skipped_because = {name: sp.get("failure_message", "") for name, sp in parsed["specs"].items() if sp["state"] == "skipped"}
    return failed, parsed["special_failure_reasons"], passed, "" if parsed["specs"] else "the filter matched no spec", states, short, skipped_because, failed_in


def short_name(name, sp):
    """The spec's top-level Describe and its It text, the containers between left out: what a person recognises it by."""
    containers = sp.get("containers") or []
    return f"{containers[0]} · {sp['leaf']}" if len(containers) > 1 and sp.get("leaf") else name


def short_spec(name, short=None):
    """The short name of a spec from a run's `short` map; the whole name when it is not known."""
    return (short or {}).get(name) or name


def run_result(repo, n, run, targets=(), errors=None):
    """What one feature run did; `targets` are the PR's own specs, which must have run and passed, so a spec the
    environment skipped (a hyperscaler spec without the license server) cannot verify a fix by its absence. `errors`
    is the nightly failure the PR fixes per spec, kept for the BeforeAll comparison."""
    out = {"n": n, "id": run.get("id"), "url": run.get("html_url", ""), "status": run.get("status"),
           "conclusion": run.get("conclusion"), "passed": 0, "failed": {}, "suite_failures": [], "note": "", "targets": {}, "short": {}, "skipped_because": {}, "failed_in": {},
           "nightly_error": {name: (errors or {})[name] for name in targets if name in (errors or {})}}
    if run.get("status") != "completed":
        out["note"] = run.get("status") or "not found"
        return out
    out["failed"], out["suite_failures"], out["passed"], out["note"], states, short, skipped_because, failed_in = report_failures(repo, run["id"])
    out["targets"] = {name: states.get(name, "not run") for name in targets}
    out["short"] = {name: short[name] for name in list(out["failed"]) + list(targets) if name in short}
    out["skipped_because"] = {name: skipped_because[name] for name in targets if name in skipped_because}
    out["failed_in"] = {name: failed_in[name] for name in targets if name in failed_in}
    if out["note"] == "no report" and out["conclusion"] != "success":
        out["note"] = BUILD_FAILED_NOTE  # a fix that does not build lands here
    elif out["conclusion"] != "success" and not out["failed"] and not out["suite_failures"] and not out["note"]:
        out["note"] = "the run failed outside the specs"
    idle = [f"`{name}` {state}" for name, state in out["targets"].items() if state != "passed" and state not in FAIL_STATES]
    if idle and not out["note"]:
        out["note"] = "the fixed spec did not run: " + ", ".join(idle)
    return out


def run_needs_the_agent(r):
    """A failed spec, a suite failure, a run that broke before the specs, or a fixed spec that never ran in either
    attempt (`lost_twice`, or `lost_apart` when each attempt lost a different one): the agent can act on it."""
    return bool(r["failed"] or r["suite_failures"] or r["note"] == BUILD_FAILED_NOTE or r.get("lost_twice") or r.get("lost_apart"))


def targets_passed(r):
    return bool(r.get("targets")) and all(s == "passed" for s in r["targets"].values())


def run_green(r):
    return (r.get("status") == "completed" and r.get("conclusion") == "success" and r.get("passed", 0) > 0 and targets_passed(r)
            and not run_needs_the_agent(r) and not r.get("note"))


def fix_fine(runs):
    """Every run finished and the fixed spec passed in each: whatever failed is not in this fix."""
    return bool(runs) and all(r.get("status") == "completed" and not r.get("note") and targets_passed(r) for r in runs) and not fix_failed(runs)


def unrelated_failures(r):
    """The failed specs of a run that are not the PR's own: a flake elsewhere in the feature."""
    return [n for n in (r.get("failed") or {}) if n not in (r.get("targets") or {})]


def unrelated_only(r):
    """A run whose fixed spec passed and whose only failures are specs outside the fix: it says nothing about the fix.
    Not a run whose second attempt failed a spec its first attempt failed too (`twice`): a spec that fails every time at
    the PR head may be one this change broke."""
    return (r.get("status") == "completed" and bool(r.get("failed")) and not r.get("suite_failures") and not r.get("note") and not r.get("twice")
            and targets_passed(r) and len(unrelated_failures(r)) == len(r["failed"]))


def container_skipped(r, name):
    """Ginkgo's own reason for the skip: its container's BeforeAll failed, or an earlier spec of its Ordered container
    did. A `Skip()` the spec calls for its environment carries the spec's own words instead."""
    return any(why in (r.get("skipped_because") or {}).get(name, "") for why in CONTAINER_SKIPS)


BEFORE_ALL_STATES = ("failed", "panicked", "timedout")


def lost_targets(r):
    """The fixed specs a run never reached because its container's setup failed: skipped for that reason, or, for the
    container's first spec, failed, panicked or timed out in the `BeforeAll` itself, since Ginkgo reports that on the
    first spec."""
    return [n for n, st in (r.get("targets") or {}).items()
            if (st == "skipped" and container_skipped(r, n))
            or (st in BEFORE_ALL_STATES and (r.get("failed_in") or {}).get(n) == "BeforeAll" and not same_failure(r, n))]


def setup_phrase(entry):
    """The stored phrase of a run entry (`setup`), or the old form from its failed names, for a result written before it."""
    return entry.get("setup") or ("on " + ", ".join(f"`{n}`" for n in (entry.get("failed") or [])[:3]))


def setup_failed_on(r):
    """Where a lost run's setup failed: on the sibling specs that failed, or in the fixed spec's own `BeforeAll`."""
    lost = lost_targets(r)
    others = [n for n in r.get("failed") or {} if n not in lost]
    if others:
        return "on " + ", ".join(f"`{short_spec(n, r.get('short'))}`" for n in others[:3])
    first = next((str(r["failed"][n]).strip().splitlines()[0][:120] for n in lost if n in (r.get("failed") or {})), "")
    return "in its `BeforeAll`" + (f" ({first})" if first else "")


def lost_setup(r):
    """A run whose fixed spec never ran because its container's setup failed: the fixed spec is `skipped` for that
    reason and every failure is outside the fix. Like `unrelated_only` it says nothing about the fix, so it is
    dispatched again once. Not a run that lost the spec in both attempts (`lost_twice`, or `lost_apart`) or failed
    the same spec twice (`twice`): a setup the fix broke fails every time, and the agent looks."""
    targets = r.get("targets") or {}
    lost = lost_targets(r)
    others = [n for n in r.get("failed") or {} if n not in lost]
    return (r.get("status") == "completed" and bool(lost) and all(st == "passed" or n in lost for n, st in targets.items())
            and bool(r.get("failed")) and not r.get("suite_failures") and not r.get("twice") and not r.get("lost_twice") and not r.get("lost_apart")
            and len(unrelated_failures(r)) == len(others))


def own_run_ids(result):
    """Every feature run this verification dispatched, the second attempts kept under `runs_rerun` included, so none
    of them is read as a PR check that went red."""
    ids = {r.get("id") for r in (result.get("runs") or []) + (result.get("runs_rerun") or [])}
    ids |= {(f.get(key) or {}).get("id") for f in result.get("runs_rerun") or [] for key in ("lost_retry", "again")}
    return {i for i in ids if i}


def no_result(r):
    """A run that gave no spec result: not completed, or completed with only a note (no report, a build that broke)."""
    return r.get("status") != "completed" or bool(r.get("note") and not r.get("failed") and not r.get("suite_failures"))


def fix_failed(runs):
    """A run the agent has to look at: the fixed spec failed, a suite failure, or a build that broke."""
    return any(run_needs_the_agent(r) and not unrelated_only(r) and not lost_setup(r) for r in runs)


def nightly_platform_image(repo, body):
    """The Platform image of the nightly the PR body names, "" when the body names no run, the nightly recorded none, or
    the read fails: the digest is a wish for the runs, not a condition of the verification."""
    m = RUN_ID.search(body or "")
    if not m:
        return ""
    try:
        return download_platform_image(repo, int(m.group(1)))
    except (RuntimeError, OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError, zipfile.BadZipFile) as e:
        print(f"::warning::could not read the platform image of nightly run {m.group(1)}: {e}", file=sys.stderr)
        return ""


def feature_runs(repo, pr, label_filter, runs, round_no, wait_minutes, now=None, targets=(), again=False, errors=None):
    """`runs` dispatches of the whole feature at the PR head, each on its own fresh cluster, and what each one did.
    `runs` is a count, or the numbers of the runs to dispatch again (`again`), named so in the Actions list."""
    now = now or time.time
    group = {"label": f"PR #{pr['number']}", "filter": label_filter, "specs": []}
    since = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    numbers = list(runs) if isinstance(runs, (list, tuple, set)) else range(1, runs + 1)
    markers = {n: f"flake-autopilot-verify-{pr['number']}-r{round_no}-{n}" + ("-again" if again else "") for n in numbers}
    for marker in markers.values():  # the workflow file comes from main; head-sha pins the code under test to the PR head
        dispatch(repo, "main", group, pr["sha"], marker, focus="", platform_image=pr.get("platform_image") or "")
    run_ids = find_runs(repo, markers, since, now() + FIND_MINUTES * 60)
    found = {n: rid for n, rid in run_ids.items() if rid}
    results = wait_runs(repo, found, since, now() + wait_minutes * 60)
    return [run_result(repo, n, results.get(n) or {}, targets, errors) for n in markers]


def check_runs(repo, sha):
    """Every check run at the commit, page by page; a red gate past the first hundred must still count."""
    runs, page = [], 1
    while True:
        batch = gh_api(f"repos/{repo}/commits/{sha}/check-runs?per_page=100&page={page}").get("check_runs", [])
        runs += batch
        if len(batch) < 100:
            return runs
        page += 1


def pr_checks(repo, sha, own_run_ids, deadline):
    """The check runs at the PR head once none is still running, the feature runs above left out; a check still
    running at the deadline stays as it is."""
    while True:
        checks = []
        for c in check_runs(repo, sha):
            url = c.get("details_url") or c.get("html_url") or ""
            run_id = int(m.group(1)) if (m := RUN_ID.search(url)) else None
            if run_id in own_run_ids:
                continue
            checks.append({"id": c["id"], "name": c["name"], "status": c["status"], "conclusion": c.get("conclusion"),
                           "url": c.get("html_url", ""), "run_id": run_id, "job_id": int(m.group(1)) if (m := JOB_ID.search(url)) else None})
        if (checks and all(c["status"] == "completed" for c in checks)) or time.time() >= deadline:
            return checks
        time.sleep(POLL_SECONDS)


def check_failures(repo, checks):
    """The red checks, one entry per workflow run: an e2e run lists its failed specs from its report, any other check
    its annotations (the lint's error lines, a failed unit test), since the agent has no tool to open a log."""
    out, seen = [], set()
    for c in checks:
        if c["status"] != "completed" or (c["conclusion"] or "") in GREEN:
            continue
        key = c["run_id"] or c["name"]
        if key in seen:
            continue
        seen.add(key)
        entry = {"name": c["name"], "url": c["url"], "run_id": c["run_id"], "job_id": c.get("job_id"), "failed": {}, "suite_failures": [], "annotations": []}
        if c["run_id"] and gh_api(f"repos/{repo}/actions/runs/{c['run_id']}").get("path") == f".github/workflows/{e2e_workflow()}":
            entry["failed"], entry["suite_failures"], _, _, _, _, _, _ = report_failures(repo, c["run_id"])
        else:
            entry["annotations"] = [redact(a.get("message") or "")[:300]
                                    for a in gh_api(f"repos/{repo}/check-runs/{c['id']}/annotations?per_page=20")]
        out.append(entry)
    return out


def red_runs(checks):
    """The workflow run ids behind the red checks, once each."""
    return sorted({c["run_id"] for c in checks if c["status"] == "completed" and (c["conclusion"] or "") not in GREEN and c["run_id"]})


def rerun_red_checks(repo, checks, deadline):
    """Re-runs the failed jobs of every red workflow run once and returns the ids seen to start again. A run that
    did not start again by the deadline is left out, so an old red result is never read as the second one."""
    rerun = []
    for run_id in red_runs(checks):
        before = gh_api(f"repos/{repo}/actions/runs/{run_id}").get("run_attempt", 1)
        try:
            gh("run", "rerun", str(run_id), "--repo", repo, "--failed")
        except RuntimeError as e:
            print(f"::warning::run {run_id} could not be re-run: {redact(str(e))[:200]}", file=sys.stderr)
            continue
        while time.time() < deadline:
            run = gh_api(f"repos/{repo}/actions/runs/{run_id}")
            if run.get("run_attempt", 1) > before or run.get("status") != "completed":
                rerun.append(run_id)
                break
            time.sleep(POLL_SECONDS)
        else:
            print(f"::warning::run {run_id} was asked to re-run but did not start again in time", file=sys.stderr)
    return rerun


def verdict_of(runs, checks, unrelated_ok=False):
    """`ready`: every feature run and every check green. `failed`: a spec, a build or a check failed, the agent can
    revise. `blocked`: a run or a check never gave a result, a person has to look. With `unrelated_ok`, after the one
    re-run, a run that failed only on specs outside the fix counts as green: the fixed spec passed in it."""
    if not checks or any(c["status"] != "completed" for c in checks):
        return "blocked"
    if any(r["status"] != "completed" or (r["note"] and not run_needs_the_agent(r)) for r in runs):
        return "blocked"
    if (fix_failed(runs) if unrelated_ok else any(run_needs_the_agent(r) for r in runs)) or any((c["conclusion"] or "") not in GREEN for c in checks):
        return "failed"
    if all(run_green(r) or (unrelated_ok and unrelated_only(r)) for r in runs):
        return "ready"
    return "blocked"


ICON = {"ready": "✅", "failed": "❌", "blocked": "🙋", "skipped": "⏭️"}


def run_ref(r, links=True):
    return f"[run {r['n']}]({r['url']})" if links and r.get("url") else f"run {r['n']}"


def check_ref(c, links=True):
    return f"[{c['name']}]({c['url']})" if links and c.get("url") else f"`{c['name']}`"


def run_line(r, accepted=False):
    """One bullet per feature run: its mark, its link, the counts, then only what went wrong. `accepted` marks a second
    attempt that failed only outside the fix and was taken as green."""
    icon = "⚠️" if accepted else "❌" if run_needs_the_agent(r) else "✅" if run_green(r) else "⚠️"
    link = f"[Run {r['n']}]({r['url']})" if r.get("id") else f"Run {r['n']}"
    total = r.get("passed", 0) + len(r.get("failed") or {})
    if r.get("status") != "completed":
        return f"{icon} {link} · {r.get('note') or r.get('status') or 'no result'}"
    what = f"{r.get('passed', 0)} of {total} passed" if total else "no specs ran"
    if r.get("failed"):
        what += ", failed: " + ", ".join(f"`{short_spec(n, r.get('short'))}`" for n in list(r["failed"])[:5])
    if r.get("suite_failures"):
        what += ", suite failure: " + r["suite_failures"][0][:160]
    idle = [f"`{short_spec(n, r.get('short'))}` {state}" for n, state in (r.get("targets") or {}).items() if state != "passed" and n not in (r.get("failed") or {})]
    if idle:
        what += ", fixed spec " + ", ".join(idle[:3])
    if r.get("note"):
        what += f" ({r['note']})"
    return f"{icon} {link} · {what}"


def checks_line(result):
    checks = result.get("checks") or []
    red = [c for c in checks if c["status"] == "completed" and (c["conclusion"] or "") not in GREEN]
    pending = [c for c in checks if c["status"] != "completed"]
    if not checks:
        return "⚠️ PR checks · none found"
    if not red and not pending:
        return f"✅ PR checks · {len(checks)} of {len(checks)} green"
    parts = []
    if red:
        parts.append("red: " + ", ".join(f"[{c['name']}]({c['url']})" for c in red[:8]))
    if pending:
        parts.append("still running: " + ", ".join(f"[{c['name']}]({c['url']})" for c in pending[:8]))
    return f"{'❌' if red else '⏳'} PR checks · {len(checks) - len(red) - len(pending)} of {len(checks)} green, " + "; ".join(parts)


def lint_line(result):
    errors = [line.replace("::error::", "") for line in result.get("lint") or [] if "::error::" in line]
    return "❌ Flake lint · " + "; ".join(errors[:6]) if errors else "✅ Flake lint · clean"


def facts(result):
    """The bullets every comment and body section carries: the lint, the feature runs, the PR checks."""
    lines = []
    if result.get("lint"):
        lines.append("- " + lint_line(result))
    lines += ["- " + run_line(r, accepted=result.get("verdict") == "ready" and unrelated_only(r)) for r in result.get("runs") or []]
    for first in result.get("runs_rerun") or []:
        if first.get("again"):
            again = first["again"]
            ref = f"[{again['id']}]({again['url']})" if again.get("id") else "it"
            lines.append(f"- Run {first['n']} was re-run once, but {ref} gave no result ({again['note']}), so its first attempt is shown")
        elif first.get("lost_apart"):
            reached = [n for n, st in (first.get("targets") or {}).items() if st == "passed"]
            missed = [n for n, st in (first.get("targets") or {}).items() if st != "passed"]
            lines.append(f"- Run {first['n']} was re-run once: its first attempt [{first['id']}]({first['url']}) reached " + ", ".join(f"`{n}`" for n in reached[:3])
                         + " but not " + ", ".join(f"`{n}`" for n in missed[:3]) + f" (setup failed {setup_phrase(first)}), and the second attempt reached the other, see Why")
        elif first.get("lost_twice"):
            lines.append(f"- Run {first['n']} was re-run once: its first attempt [{first['id']}]({first['url']}) failed in setup before the fixed spec ran, {setup_phrase(first)}, "
                         "and the second attempt did not reach it either, so this change may have broken the setup")
        elif first.get("lost_retry"):
            again = first["lost_retry"]
            lines.append(f"- Run {first['n']} was re-run once, but [{again['id']}]({again['url']}) never reached the fixed spec, its setup failed {setup_phrase(again)}, "
                         "so its first attempt, where the fixed spec passed, is shown")
        elif first.get("twice"):
            lines.append(f"- Run {first['n']} was re-run once: its first attempt [{first['id']}]({first['url']}) failed on "
                         + ", ".join(f"`{n}`" for n in first["twice"][:3]) + " as well, so it is not taken as a flake elsewhere")
        elif first.get("lost"):
            lines.append(f"- Run {first['n']} was re-run once: its first attempt [{first['id']}]({first['url']}) failed in setup before the fixed spec ran, {setup_phrase(first)}")
        else:
            lines.append(f"- Run {first['n']} was re-run once: its first attempt [{first['id']}]({first['url']}) failed on "
                         + ", ".join(f"`{n}`" for n in first["failed"][:3]) + ", specs this PR does not touch")
    if result.get("checks_rerun"):
        lines.append("- PR checks re-run once: " + ", ".join(f"[{i}](https://github.com/{result['repo']}/actions/runs/{i})" for i in result["checks_rerun"]))
    if result.get("runs"):
        lines.append("- " + checks_line(result))
    return lines


def round_lines(result):
    """The round for the PR body's Verification section and the job summary: the verdict, then one bullet per fact."""
    lines = [f"**Round {result['round']}: {result['verdict']}** {ICON.get(result['verdict'], '')}".rstrip()]
    if result.get("reason"):
        lines.append(f"- {result['reason']}")
    return lines + facts(result)


def why_lines(result, links=True):
    """Why the round did not pass, one short line each, problems first, then what the fixed spec did. Without `links`
    the lines are plain text, for Slack and the status line."""
    runs = result.get("runs") or []
    problems, context = [], []
    if result.get("reason"):
        problems.append(result["reason"])
    errors = [line.replace("::error::", "") for line in result.get("lint") or [] if "::error::" in line]
    if errors:
        problems.append("Flake lint failed: " + errors[0][:160])
    for r in runs:
        if r.get("lost_twice"):
            never = r.get("never_ran") or []
            head = (", ".join(f"`{short_spec(n, r.get('short'))}`" for n in never[:3]) + " never ran in either attempt of") if never and len(r.get("targets") or {}) > 1 else "The fixed spec never ran in either attempt of"
            problems.append(f"{head} {run_ref(r, links)}: its container's setup failed {setup_failed_on(r)}")
            continue
        if r.get("lost_apart"):
            la, names = r["lost_apart"], lambda specs: ", ".join(f"`{short_spec(n, r.get('short'))}`" for n in specs[:3])  # noqa: E731
            first = f"[{la['first']['id']}]({la['first']['url']})" if links else f"its first attempt {la['first']['id']}"
            problems.append(f"The fixed specs never ran together in {run_ref(r, links)}: {names(la['first']['skipped'])} never ran in {first} (setup failed {setup_phrase(la['first'])}) "
                            f"and {names(la['skipped'])} not in the second (setup failed {la.get('setup') or setup_failed_on(r)}); each fixed spec passed once")
            continue
        if no_result(r):
            problems.append(f"No result from {run_ref(r, links)} ({r.get('note') or r.get('status')})")
            continue
        if lost_setup(r):
            problems.append(f"The fixed spec never ran in {run_ref(r, links)}: its container's setup failed {setup_failed_on(r)}")
            continue
        bad = [f"`{short_spec(n, r.get('short'))}` {state}" for n, state in (r.get("targets") or {}).items() if state != "passed"]
        if bad:
            problems.append(f"The fixed spec did not pass in {run_ref(r, links)}: " + ", ".join(bad[:3]))
        twice = r.get("twice") or []
        if twice:
            problems.append(", ".join(f"`{short_spec(n, r.get('short'))}`" for n in twice[:3]) + f" failed in both attempts of {run_ref(r, links)}, so this change may have broken it")
        others = [n for n in unrelated_failures(r) if n not in twice]
        if others:
            problems.append(f"A spec this PR does not touch failed in {run_ref(r, links)}: " + ", ".join(f"`{short_spec(n, r.get('short'))}`" for n in others[:3]))
        if r.get("suite_failures"):
            problems.append(f"Suite failure in {run_ref(r, links)}: {r['suite_failures'][0][:160]}")
    for c in result.get("checks") or []:
        if c["status"] == "completed" and (c["conclusion"] or "") not in GREEN:
            problems.append(f"PR check {check_ref(c, links)} is red")
        elif c["status"] != "completed":
            problems.append(f"PR check {check_ref(c, links)} was still running")
    if runs and all(r.get("status") == "completed" and not r.get("note") and targets_passed(r) for r in runs):
        context.append(f"The fixed spec passed in all {len(runs)} runs" if len(runs) > 1 else "The fixed spec passed")
    return problems[:8] + context


def with_status(body, text):
    """The one-line status at the top of the PR body, replaced on every step, so the PR says why it is in its state."""
    block = f"{STATUS_START}\n> {text}\n{STATUS_END}"
    body = (body or "").replace("\r\n", "\n")
    if STATUS_START in body and STATUS_END in body:
        start, end = body.index(STATUS_START), body.index(STATUS_END) + len(STATUS_END)
        return body[:start] + block + body[end:]
    return block + "\n\n" + body.lstrip("\n")


def status_text(result, last_round, marked_ready=True, pending=False):
    """What the top of the PR body says about its state; `pending` while the hand-over has not run yet."""
    verdict, n = result["verdict"], result["round"]
    if verdict == "ready":
        count = len(result.get("unrelated") or [])
        note = f" ⚠️ {'One run' if count == 1 else f'{count} runs'} failed on specs outside this fix, see the last comment." if count else ""
        if pending:
            return f"✅ **Status:** verified in round {n}, being handed over for review.{note}"
        if not marked_ready:
            return f"🙋 **Status:** verified in round {n}, but the bot could not mark it ready. A person has to.{note}"
        return f"✅ **Status:** verified in round {n}, ready for review.{note}"
    if verdict == "failed" and not last_round:
        return f"🔄 **Status:** round {n} failed, the fixer is revising. Draft until the verification passes."
    why = why_lines(result, links=False)
    return "🙋 **Status:** draft, needs a person. " + (f"{why[0].rstrip('.')}, see the last comment." if why else "See the last comment.")


def with_verification(body, result):
    """The PR body with this round added to its Verification section, or the section started."""
    block = "\n".join(round_lines(result))
    if SECTION_START in body and SECTION_END in body:
        start, end = body.index(SECTION_START) + len(SECTION_START), body.index(SECTION_END)
        return body[:start] + body[start:end].rstrip() + "\n\n" + block + "\n" + body[end:]
    return body.rstrip() + f"\n\n{SECTION_START}\n## Verification\n\n{block}\n{SECTION_END}\n"


def requested_teams(repo, number, review_token=""):
    """The teams asked for a review, read with the app token first: the job token does not see team requests (#9521's
    hand-over read none five minutes after the code owners' request). An unreadable answer counts as none."""
    reads = [lambda: gh("api", f"repos/{repo}/pulls/{number}", "--jq", ".requested_teams[].slug")]
    if review_token:
        reads.insert(0, lambda: gh_as(review_token, "api", f"repos/{repo}/pulls/{number}", "--jq", ".requested_teams[].slug"))
    for read in reads:
        try:
            teams = set(read().split())
        except RuntimeError:
            teams = set()
        if teams:
            return teams
    return set()


def request_review(repo, number, team, reviewers, review_token, flipped=False):
    """Ask the team with the app token; without one, or when that fails, ask the named people; '' when nobody could be asked.
    A refused team request that is on the PR anyway counts as asked, and so does one after a flip the bot made in this
    hand-over: the code owners ask the team the second the PR leaves draft (#9521's timeline shows the flip and the
    team request at the same time), even when no token here can read that request."""
    if team and review_token:
        try:
            gh_as(review_token, "api", "-X", "POST", f"repos/{repo}/pulls/{number}/requested_reviewers", "-f", f"team_reviewers[]={team}")
            return f"team `{team}`"
        except RuntimeError as e:
            if team in requested_teams(repo, number, review_token) or flipped:
                print(f"::notice::team {team} is already asked for the review ({e})", file=sys.stderr)
                return f"team `{team}`"
            print(f"::warning::could not ask team {team} for a review: {e}", file=sys.stderr)
    names = [n.strip() for n in reviewers.split(",") if n.strip()]
    if names:
        try:
            gh("api", "-X", "POST", f"repos/{repo}/pulls/{number}/requested_reviewers", *[a for n in names for a in ("-f", f"reviewers[]={n}")])
            return ", ".join(names)
        except RuntimeError as e:
            print(f"::warning::could not ask {names} for a review: {e}", file=sys.stderr)
    return ""


def only_elsewhere(result):
    """The fix itself is fine and the round did not pass only because of specs outside it: a failed round, or one
    blocked because the second attempt gave no result."""
    unfinished = any(f.get("again") for f in result.get("runs_rerun") or [])
    return (result["verdict"] == "failed" or (result["verdict"] == "blocked" and unfinished)) and fix_fine(result.get("runs") or [])


def can_do(result):
    """What a person can do, with the re-run a click away."""
    url = WORKFLOW_URL.format(repo=result["repo"])
    label = f", label `{result['filter']}`" if result.get("filter") else ""
    lines = ["**What you can do**", f"- [Re-run the verification]({url}) with PR {result['pr']}, round {result['round'] + 1}{label}"]
    if only_elsewhere(result):
        lines.append("- Or mark this PR ready for review if you agree the failure is not in this fix")
    return lines


def unrelated_phrase(u):
    """`failed on A, then on B` when the two attempts failed different specs, else `failed on A`; a run whose attempts
    failed the same spec is the agent's and never gets here."""
    names = lambda specs: ", ".join(f"`{n}`" for n in specs[:3])  # noqa: E731
    first = u.get("first_specs") or []
    if first and set(first) != set(u["specs"]):
        return f"run {u['n']} failed on {names(first)}, then on {names(u['specs'])}, all outside this fix"
    return f"run {u['n']} failed on {names(u['specs'])}, outside this fix"


def unrelated_note(result, team):
    """The hand-over's note about a run that failed in both attempts on specs outside the fix."""
    items = []
    for u in result.get("unrelated") or []:
        first = next((f for f in result.get("runs_rerun") or [] if f["n"] == u["n"]), None)
        links = f"[first]({first['url']}), [second]({u['url']})" if first else f"[run {u['n']}]({u['url']})"
        phrase = unrelated_phrase(u)
        if first and first.get("lost_retry"):  # the first attempt stands: its re-run never reached the fixed spec
            again = first["lost_retry"]
            phrase += f", and its second attempt never reached the fixed spec, its setup failed {setup_phrase(again)}"
            links = f"[first]({u['url']}), [second]({again['url']})"
        items.append(f"{phrase} ({links})")
    return ("⚠️ **Note** · " + "; ".join(items) + ". The fixed spec passed in every run, so the PR is handed over anyway; "
            f"@loft-sh/{team}, decide whether those specs need a ticket.")


def comment_text(result, asked, team, last_round, marked_ready=True):
    verdict, n, limit = result["verdict"], result["round"], result.get("max_rounds", 3)
    if verdict == "ready":
        head = "### ✅ Verified, ready for review" if marked_ready else "### 🙋 Verified, but still a draft"
        state = "Marked ready for review." if marked_ready else "The bot could not mark it ready, a person has to."
        who = f"Review requested from {asked}." if asked else f"@loft-sh/{team} please review."
        tail = ([unrelated_note(result, team)] if result.get("unrelated") else []) + [f"{state} {who}" + late_checks_text(result)]
        return "\n".join([head, "", *facts(result), "", *tail])
    why = ["**Why**"] + [f"- {line}" for line in why_lines(result)]
    if verdict == "failed" and not last_round:
        return "\n".join([f"### 🔄 Round {n} failed, the fixer will revise", "", *facts(result), "", *why, "",
                          f"**Next** · the fixer looks at the failure and runs round {n + 1} of {limit}."])
    head = "### 🙋 Needs a person: " + (f"round {n} failed and {limit} rounds is the limit" if verdict == "failed" else "the verification could not finish")
    text = "\n".join([head, "", *facts(result), "", *why, "", *can_do(result)])
    more = flake_elsewhere(result, team) if verdict == "failed" else ""
    return text + (f"\n\n{more.strip()}" if more else "")


def late_checks_text(result):
    """The checks that start when the PR leaves draft, when one did not end green or they could not be read."""
    late = result.get("checks_after_ready") or {}
    red, pending = late.get("red") or [], late.get("pending") or []
    if late.get("unread"):
        return f" The checks after the flip could not be read ({late['unread']}), please look."
    if not red and not pending:
        return ""
    names = ", ".join(f"[{c['name']}]({c['url']})" for c in red + pending)
    what = "went red" if red and not pending else "was still running at the deadline" if pending and not red else "did not end green"
    return f" After the flip, {names} {what}, please look."


def settle_after_ready(repo, sha, own_run_ids, deadline):
    """The checks the ready flip starts (Cursor Bugbot, a workflow on ready_for_review) have to finish before the thread
    hears of the PR: a grace for them to register, then the usual wait. Red and still-running ones are named."""
    time.sleep(READY_GRACE_SECONDS)
    try:
        checks = pr_checks(repo, sha, own_run_ids, deadline)
    except RuntimeError as e:  # the PR is ready already: the review request and the replies must still follow
        print(f"::warning::could not read the checks after the flip: {redact(str(e))[:200]}", file=sys.stderr)
        return {"red": [], "pending": [], "unread": redact(str(e))[:160]}
    return {"red": [{"name": c["name"], "url": c["url"]} for c in checks if c["status"] == "completed" and (c["conclusion"] or "") not in GREEN],
            "pending": [{"name": c["name"], "url": c["url"]} for c in checks if c["status"] != "completed"]}


def gh_with_body(text, *args):
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
        f.write(text)
    try:
        return gh(*args, "--body-file", f.name)
    finally:
        os.unlink(f.name)


def finish(args, result):
    with open(args.out, "w") as f:
        json.dump(result, f, indent=2)
    if args.summary:
        lines = ["", f"### Verification of PR #{result['pr']}, round {result['round']}: {result['verdict']}"] + round_lines(result)[1:]
        with open(args.summary, "a") as f:
            f.write("\n".join(lines) + "\n")
    if args.github_output:
        write_output(args.github_output, "verdict", result["verdict"])
        write_output(args.github_output, "needs-person", "true" if result.get("needs_person") else "false")


def person_reason(result):
    """What the Slack thread hears, short and without links; the PR comment the reply links carries the detail."""
    return "; ".join(why_lines(result, links=False)[:5]) or f"round {result['round']} {result['verdict']}, see the PR comment"


def person_fields(result, extra=(), nxt=""):
    """The lines the Slack thread shows when a person is needed, and what to do next."""
    result["needs_person"] = True
    result["person_why"] = (list(extra) + why_lines(result, links=False))[:6]
    result["person_next"] = nxt or ("re-run the verification, or mark it ready if the failure is not in this fix" if only_elsewhere(result)
                                    else "look at the PR comment, then re-run the verification")
    result["person_reason"] = "; ".join(result["person_why"]) or f"round {result['round']} {result['verdict']}, see the PR comment"


def comment_url(out):
    m = re.search(r"https://github\.com/\S+#issuecomment-\d+", out or "")
    return m.group(0) if m else ""


def exit_code(result, last_round):
    """0 when the loop goes on or is done; 1 when a person has to look (blocked, or still failed in the last round)."""
    if result["verdict"] in ("ready", "skipped"):
        return 0
    return 0 if result["verdict"] == "failed" and not last_round else 1


def record(args, pr, result, last_round):
    """The round goes into the PR body and, unless the PR is ready (the hand-over comments then), a comment."""
    pr_now = pull_request(args.repo, pr["number"])  # a person may have edited the body meanwhile
    if pr_now["sha"] != pr["sha"] and result["verdict"] != "skipped":
        result["verdict"], result["reason"] = "blocked", f"the head moved to {pr_now['sha'][:12]} during the verification"
    body = with_status(with_verification(pr_now["body"], result), status_text(result, last_round, pending=True))
    gh_with_body(body, "pr", "edit", str(pr["number"]), "--repo", args.repo)
    if result["verdict"] != "ready":
        if result["verdict"] == "blocked" or last_round:
            person_fields(result)
        text = comment_text(result, "", args.team, last_round)
        result["comment_url"] = comment_url(gh_with_body(text, "pr", "comment", str(pr["number"]), "--repo", args.repo))


def verify(args):
    started = time.time()
    pr = pull_request(args.repo, args.pr)
    base = {"repo": args.repo, "pr": pr["number"], "url": pr["url"], "branch": pr["branch"], "head_sha": pr["sha"],
            "base_sha": pr["base_sha"], "author": pr["author"], "round": args.round, "max_rounds": args.max_rounds,
            "filter": args.filter, "runs": [], "checks": [], "check_failures": [], "lint": [], "specs": pr_spec_details(pr["body"])}
    base["targets"] = [s["full_name"] for s in base["specs"]]  # on every exit, the lint's included: a revision's lookup starts from them
    reason = skip_reason(args.repo, pr)
    if reason:  # the thread was promised a reply about this PR: it hears that nothing was verified, and why
        print(f"nothing to verify: {reason}")
        finish(args, {**base, "verdict": "skipped", "reason": reason, "needs_person": True, "person_reason": f"the verification was skipped: {reason}",
                      "person_why": [f"the verification was skipped: {reason}"]})
        return 0
    last_round = args.round >= args.max_rounds
    if not args.filter:  # an unlabeled group: nothing to dispatch, but the PR is told instead of staying a silent draft
        result = {**base, "verdict": "blocked", "reason": NO_FILTER}
        record(args, pr, result, last_round)
        finish(args, result)
        return exit_code(result, last_round)
    markers = f"flake-autopilot-verify-{pr['number']}-r{args.round}-1 to -{args.runs}"
    files, lint_lines = [], []
    try:
        files = pr_files(args.repo, pr["number"])
        roots = test_roots()
        outside = [f for f in files if not f.startswith(roots)]
        if outside:  # a bot commit outside the test roots would run with the Ginkgo workflow's credentials; a person decides
            where = " or ".join(f"`{r}`" for r in roots)
            result = {**base, "files": files, "verdict": "blocked", "reason": f"files outside {where}: " + ", ".join(f"`{f}`" for f in outside[:8])}
            record(args, pr, result, last_round)
            finish(args, result)
            return exit_code(result, last_round)
        passed, lint_lines = lint(args.repo, pr["number"], args.lint)
        if not passed:
            result = {**base, "files": files, "lint": lint_lines, "verdict": "failed"}
            record(args, pr, result, last_round)
            finish(args, result)
            print(f"PR #{pr['number']} round {args.round}: {result['verdict']} (the flake lint)")
            return exit_code(result, last_round)
        targets = base["targets"]
        if not targets:  # without the spec's name a green run proves nothing, and the agent cannot fix a body by revising
            result = {**base, "files": files, "lint": lint_lines, "verdict": "blocked", "reason": NO_SPEC}
            record(args, pr, result, last_round)
            finish(args, result)
            return exit_code(result, last_round)
        dispatched = time.time()
        errors = nightly_errors(pr["body"])
        pr["platform_image"] = nightly_platform_image(args.repo, pr["body"])
        runs = feature_runs(args.repo, pr, args.filter, args.runs, args.round, args.wait_min, targets=targets, errors=errors)
        took = time.time() - dispatched
        own = {r["id"] for r in runs if r["id"]}
        checks = pr_checks(args.repo, pr["sha"], own, time.time() + args.checks_wait_min * 60)
        result = {**base, "files": files, "lint": lint_lines, "runs": runs, "checks": checks,
                  "check_failures": check_failures(args.repo, checks), "verdict": verdict_of(runs, checks)}
        # Green feature runs and a red PR check: most often a spec this PR does not touch. One re-run of the failed
        # jobs before the agent is asked, so a flake elsewhere does not cost a revise round. The second wait stays
        # inside the job's time budget; a check still running at its end leaves the verdict `blocked`, as always.
        budget_end = started + args.total_min * 60
        again = [r["n"] for r in runs if unrelated_only(r) or lost_setup(r)]
        unrelated_ok = False
        if args.rerun_checks and again and result["verdict"] == "failed" and not fix_failed(runs) and time.time() + max(took, 20 * 60) < budget_end:
            result["runs_rerun"] = [{"n": r["n"], "id": r["id"], "url": r["url"], "failed": [short_spec(n, r.get("short")) for n in r["failed"]],
                                     **({"lost": True, "targets": r.get("targets") or {}, "setup": setup_failed_on(r)} if lost_setup(r) else {})} for r in runs if r["n"] in again]
            first_runs = {r["n"]: r for r in runs}
            firsts = {r["n"]: set(r["failed"]) for r in runs if r["n"] in again}
            replaced = {r["n"]: r for r in feature_runs(args.repo, pr, args.filter, again, args.round, max(1, min(args.wait_min, int((budget_end - time.time()) / 60))),
                                                        targets=targets, again=True, errors=errors)}
            lost_first = {f["n"] for f in result["runs_rerun"] if f.get("lost")}
            unfinished = {n: r for n, r in replaced.items() if no_result(r)}
            # A second attempt that lost a spec the first attempt had passed leaves the first standing, as a run that failed
            # only on other specs: the fix was exercised once there, and the round goes on as after any re-run.
            lost_retry = {n: r for n, r in replaced.items() if n not in unfinished and n not in lost_first and lost_setup(r)
                          and not (firsts.get(n, set()) & set(r.get("failed") or {}))}  # the same spec again is `twice`, the agent's
            for n, r2 in replaced.items():
                if n in unfinished or n in lost_retry:
                    continue
                if n in lost_first and lost_setup(r2):  # the setup, not a flake elsewhere: the second attempt never reached the spec
                    never = sorted(set(lost_targets(first_runs[n])) & set(lost_targets(r2)))
                    if never:
                        r2["lost_twice"], r2["never_ran"] = True, never
                    else:  # each attempt lost a different fixed spec, and each fixed spec passed once: the agent hears exactly that
                        f1 = first_runs[n]
                        r2["lost_apart"] = {"first": {"id": f1["id"], "url": f1["url"], "skipped": lost_targets(f1), "failed": list(f1["failed"]), "setup": setup_failed_on(f1)},
                                            "skipped": lost_targets(r2), "setup": setup_failed_on(r2)}
                elif firsts.get(n, set()) & set(r2.get("failed") or {}):
                    r2["twice"] = sorted(firsts[n] & set(r2["failed"]))
            runs = [r if r["n"] in unfinished or r["n"] in lost_retry else replaced.get(r["n"], r) for r in runs]
            own |= {r["id"] for r in replaced.values() if r["id"]}
            for first in result["runs_rerun"]:
                r2 = replaced.get(first["n"]) or {}
                if first["n"] in unfinished:
                    first["again"] = {"id": r2.get("id"), "url": r2.get("url") or "", "note": r2.get("note") or r2.get("status") or "no result"}
                elif first["n"] in lost_retry:
                    first["lost_retry"] = {"id": r2.get("id"), "url": r2.get("url") or "", "failed": [short_spec(n, r2.get("short")) for n in r2["failed"]], "setup": setup_failed_on(r2)}
                elif r2.get("lost_twice"):
                    first["lost_twice"] = True
                elif r2.get("lost_apart"):
                    first["lost_apart"] = True
                elif r2.get("twice"):
                    first["twice"] = [short_spec(n, r2.get("short")) for n in r2["twice"]]
            unrelated_ok = not unfinished
            result.update(runs=runs, verdict=verdict_of(runs, checks, unrelated_ok=unrelated_ok))
            if unfinished and not fix_failed(runs):
                result.update(verdict="blocked", reason="The re-run of " + ", ".join(
                    f"run {n} did not reach the fixed spec ({r.get('note') or 'skipped'})" if r.get("status") == "completed" else f"run {n} ({r.get('note') or r.get('status')}) gave no result in the job's budget"
                    for n, r in sorted(unfinished.items())) + ", so its first attempt stands")
        runs_fine = all(run_green(r) or (unrelated_ok and unrelated_only(r)) for r in runs)
        if args.rerun_checks and result["verdict"] == "failed" and runs_fine and time.time() + 20 * 60 < budget_end:
            rerun = rerun_red_checks(args.repo, checks, time.time() + 5 * 60)
            if rerun:
                time.sleep(POLL_SECONDS)  # the check runs of a restarted run follow its status by a moment
                checks = pr_checks(args.repo, pr["sha"], own, min(time.time() + args.checks_wait_min * 60, budget_end))
                result.update(checks=checks, check_failures=check_failures(args.repo, checks), verdict=verdict_of(runs, checks, unrelated_ok=unrelated_ok), checks_rerun=rerun)
        if result["verdict"] == "ready" and any(unrelated_only(r) for r in runs):
            firsts = {f["n"]: f["failed"] for f in result.get("runs_rerun") or []}
            result["unrelated"] = [{"n": r["n"], "id": r["id"], "url": r["url"], "specs": [short_spec(n, r.get("short")) for n in r["failed"]],
                                    "first_specs": firsts.get(r["n"], [])} for r in runs if unrelated_only(r)]
    except Exception as e:  # noqa: BLE001 - the PR is told before the job fails, so the dispatched runs are not a mystery
        result = {**base, "files": files, "lint": lint_lines, "verdict": "blocked",
                  "reason": "the verification crashed: " + redact(str(e))[:300] + f"; feature runs, if dispatched, are named {markers} in the Actions list"}
        record(args, pr, result, last_round)
        finish(args, result)
        raise
    record(args, pr, result, last_round)
    finish(args, result)
    print(f"PR #{pr['number']} round {args.round}: {result['verdict']}")
    return exit_code(result, last_round)


def flake_elsewhere(result, team):
    """The sentence for a PR check that stayed red after its one re-run while every feature run was green: the failure
    is in a spec this PR does not fix, and a person decides whether it needs a ticket. The bot never files one from
    a revision."""
    if fix_failed(result.get("runs", [])):
        return ""
    rerun = result.get("checks_rerun") or []
    red = [c for c in result.get("check_failures", []) if c.get("run_id") in rerun and c.get("failed")]  # re-run, and specs failed
    if not red:
        return ""
    names = ", ".join(f"[{c['name']}]({c['url']})" for c in red[:4])
    return (f" The fixed spec passed in every whole-feature run and {names} stayed red after one re-run, so the failure is in a spec this "
            f"PR does not fix. @loft-sh/{team}, decide whether that spec needs a ticket.")


def next_round(args):
    """After the revise job: a new commit on the PR starts the next round; otherwise a person is told why not."""
    with open(args.out) as f:
        result = json.load(f)
    pr = pull_request(args.repo, result["pr"])
    if pr["state"] != "open" or not pr["draft"]:  # a person closed it or took it over: nothing to say
        print(f"no next round: PR #{pr['number']} is {pr['state']}, draft {pr['draft']}")
        return 0
    reason, words = "", ""
    if args.agent_result and os.path.isfile(args.agent_result):
        try:
            with open(args.agent_result) as f:
                answer = json.load(f)  # already redacted by agent_result.py
            reason = (answer.get("reason") or "")[:2000]
            words = said(answer)
        except (ValueError, AttributeError):
            reason, words = "", ""
    pushed = pr["sha"] != result["head_sha"]
    following = result["round"] + 1
    if pushed and following <= args.max_rounds:
        gh("workflow", "run", "flake-autopilot-verify.yaml", "--repo", args.repo, "--ref", "main",
           "-f", f"pr-number={pr['number']}", "-f", f"round={following}", "-f", f"ginkgo-label={result['filter']}")
        print(f"revision {pr['sha'][:12]} pushed; round {following} started")
        return 0
    limit, n = args.max_rounds, result["round"]
    if pushed:
        head, intro = f"### 🙋 Needs a person: {limit} rounds is the limit", f"A revision was pushed after round {n}, but {limit} rounds is the limit, so it stays unverified and this PR stays a draft."
        extra, nxt, status = [f"{limit} rounds is the limit and the last revision is unverified"], "review the last revision by hand, or re-run the verification", f"{limit} rounds is the limit and the last revision is unverified"
    else:
        head, intro = f"### 🙋 Needs a person: no revision after round {n}", "The fixer did not push a revision, so this PR stays a draft."
        extra, nxt, status = ["The fixer did not revise, so the PR stays a draft"] + ([f"The fixer says: {words}"] if words else []), "", f"the fixer did not revise after round {n}"
    why = ["**Why**"] + [f"- {line}" for line in why_lines(result)]
    details = ["", "<details>", "<summary>The fixer's full reason</summary>", "", reason, "", "</details>"] if reason else []
    more = flake_elsewhere(result, args.team)
    text = "\n".join([head, "", intro, "", *why, "", *can_do(result), *details]) + (f"\n\n{more.strip()}" if more else "")
    gh_with_body(with_status(pr["body"], f"🙋 **Status:** draft, needs a person. {status[0].upper() + status[1:]}, see the last comment."),
                 "pr", "edit", str(pr["number"]), "--repo", args.repo)
    result["comment_url"] = comment_url(gh_with_body(text, "pr", "comment", str(pr["number"]), "--repo", args.repo))
    person_fields(result, extra=extra, nxt=nxt)
    with open(args.out, "w") as f:
        json.dump(result, f, indent=2)
    if args.github_output:
        write_output(args.github_output, "needs-person", "true")
    print("no next round: " + ("round limit" if pushed else "no revision pushed"))
    return 0


def hand_over(args):
    """Mark the PR ready and ask for the review, from the saved result; the app token is minted just before this."""
    with open(args.out) as f:
        result = json.load(f)
    if result["verdict"] != "ready":
        print(f"nothing to hand over: {result['verdict']}")
        return 0
    pr = pull_request(args.repo, result["pr"])
    if pr["sha"] != result["head_sha"] or not pr["draft"] or pr["state"] != "open":
        print(f"not handing over PR #{pr['number']}: head {pr['sha'][:12]}, draft {pr['draft']}, {pr['state']}")
        if pr["draft"] and pr["state"] == "open":  # still the bot's draft, but with a head nobody verified
            gh_with_body(with_status(pr["body"], f"🙋 **Status:** the head moved to {pr['sha'][:12]} after round {result['round']} was verified, re-run the verification."),
                         "pr", "edit", str(pr["number"]), "--repo", args.repo)
        return 1
    marked_ready = mark_ready(args.repo, pr["number"], os.environ.get("REVIEW_TOKEN", ""))
    own = own_run_ids(result)
    result["checks_after_ready"] = (settle_after_ready(args.repo, pr["sha"], own, time.time() + 60 * args.settle_min)
                                    if marked_ready else {"red": [], "pending": []})
    asked = request_review(args.repo, pr["number"], args.team, args.reviewers, os.environ.get("REVIEW_TOKEN", ""), flipped=marked_ready)
    body = pull_request(args.repo, pr["number"])["body"]  # read again: a person may have edited it during the wait
    gh_with_body(with_status(body, status_text(result, False, marked_ready)), "pr", "edit", str(pr["number"]), "--repo", args.repo)
    gh_with_body(comment_text(result, asked, args.team, False, marked_ready), "pr", "comment", str(pr["number"]), "--repo", args.repo)
    result["review_requested"] = asked
    result["marked_ready"] = marked_ready
    with open(args.out, "w") as f:
        json.dump(result, f, indent=2)
    print(f"PR #{pr['number']} {'ready for review' if marked_ready else 'verified, a person has to mark it ready'}"
          + (f", asked {asked}" if asked else ", nobody could be asked"))
    return 0


def mark_ready(repo, number, review_token):
    """True when the PR is out of draft: the job token first, then the app token. A refusal is a warning, not the end
    of the hand-over: the review is still asked for and the thread is still told, a person flips the PR."""
    try:
        gh("pr", "ready", str(number), "--repo", repo)
        return True
    except RuntimeError as e:
        print(f"::warning::gh pr ready with the job token failed: {redact(str(e))[:200]}", file=sys.stderr)
    if review_token:
        try:
            gh_as(review_token, "pr", "ready", str(number), "--repo", repo)
            return True
        except RuntimeError as e:
            print(f"::warning::gh pr ready with the app token failed: {redact(str(e))[:200]}", file=sys.stderr)
    print(f"::warning::PR #{number} stays a draft, a person has to mark it ready", file=sys.stderr)
    return False


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", "loft-sh/loft-enterprise"))
    ap.add_argument("--pr", type=int, required=True)
    ap.add_argument("--round", type=int, default=1)
    ap.add_argument("--max-rounds", type=int, default=3)
    ap.add_argument("--filter", default="", help="the group's Ginkgo label filter: the whole feature runs")
    ap.add_argument("--runs", type=int, default=3)
    ap.add_argument("--wait-min", type=int, default=150)
    ap.add_argument("--checks-wait-min", type=int, default=120, help="the PR gate restarts with every revision")
    ap.add_argument("--rerun-checks", type=int, choices=(0, 1), default=1, help="1 re-runs a red PR check once when the feature runs are green, 0 never")
    ap.add_argument("--total-min", type=int, default=330, help="the whole verification's time budget, under the job's timeout")
    ap.add_argument("--lint", default=setting("LINT", "hack/flake-lint.sh"))
    ap.add_argument("--team", default="eng-qa")
    ap.add_argument("--reviewers", default="", help="logins to ask when the team cannot be, comma separated")
    ap.add_argument("--hand-over", action="store_true", help="mark the PR ready and ask for the review from --out")
    ap.add_argument("--settle-min", type=int, default=15, help="how long the hand-over waits for the checks the ready flip starts")
    ap.add_argument("--next-round", action="store_true", help="after a revision: start the next round from --out, or comment")
    ap.add_argument("--agent-result", default="", help="agent-result.json of the revise step, for the comment's reason")
    ap.add_argument("--out", required=True)
    ap.add_argument("--summary")
    ap.add_argument("--github-output")
    args = ap.parse_args()
    if args.hand_over:
        return hand_over(args)
    if args.next_round:
        return next_round(args)
    return verify(args)


if __name__ == "__main__":
    sys.exit(main())
