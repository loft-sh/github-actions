#!/usr/bin/env python3
"""Build the flake fixer's input for a revision: the draft PR it opened, the verification that failed, and the
job-log lines of each failed spec, so the agent can correct its own fix on the same branch."""

import argparse
import json
import os
import re
import subprocess
import sys

from agent_input import known_for, clean, excerpt_for
from collect_nightly import gh_api, redact, repo_name, test_roots, write_output
from select_groups import MESSAGE_LIMIT
from verify_fix import BUILD_FAILED_NOTE as BUILD_FAILED, pr_files

PROMPT_TEMPLATE = (
    "The draft pull request the flake fixer opened for a flaky {repo} e2e spec did not pass its "
    "verification. The input is the pull request, the lint, the whole-feature runs and PR checks that ran on it, "
    "and the lines each failed spec printed. Follow your instructions for a revision: work out why the runs "
    "failed, correct your fix on the same branch or say why you cannot, and return only the JSON object your "
    "output schema describes. A run with `first_attempt` is the second attempt of one dispatched again, and "
    "`first_attempt` names the first with its failed specs and its target results; `skipped_because` is Ginkgo's reason "
    "when a fixed spec never ran, `lost_twice` says neither attempt reached it, and `lost_apart` says each attempt "
    "lost a different one of the fixed specs while each passed once. A run with `second_attempt` is a first attempt "
    "that stands because its re-run, named there, never reached the fixed spec."
)
MAX_EXCERPT_CHARS = 60000  # shared by every failed spec of the round, the budget the nightly input has


def prompt(repo):
    """The prompt for a revision in `repo` (`owner/name`): it names the repository."""
    return PROMPT_TEMPLATE.format(repo=repo_name(repo))

TAIL_LINES = 150
MAX_TAIL_CHARS = 8000
EXIT_CODE_ONLY = re.compile(r"^Process completed with exit code \d+\.?$")  # GitHub's own annotation on every failed job


def cut_message(message):
    """A failure message cut the way the nightly input cuts it."""
    return message if len(message) <= MESSAGE_LIMIT else message[:MESSAGE_LIMIT] + "\n[truncated]"


def informative(annotations):
    """The annotations that say more than the exit code."""
    return [a for a in annotations if not EXIT_CODE_ONLY.match(a.strip())]


def ginkgo_job(repo, run_id):
    """The run's Ginkgo job: "Run Ginkgo E2E tests" on a PR or nightly run, "Flake autopilot rerun (...)" when the autopilot dispatched it."""
    jobs = gh_api(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100").get("jobs", [])
    return next((j for j in jobs if "ginkgo" in j["name"].lower() or j["name"].startswith("Flake autopilot rerun")), None)


def job_log_lines(repo, job_id):
    """The cleaned lines of a job's log, or none when it cannot be read."""
    try:
        text = gh_api(f"repos/{repo}/actions/jobs/{job_id}/logs", binary=True).decode("utf-8", errors="replace")
    except subprocess.CalledProcessError as e:
        print(f"::warning::job log {job_id} unavailable: {e}", file=sys.stderr)
        return []
    return [clean(line) for line in text.splitlines()]


def run_log_lines(repo, run_id):
    job = ginkgo_job(repo, run_id)
    return job_log_lines(repo, job["id"]) if job else []


def tail(lines):
    return redact("\n".join(lines[-TAIL_LINES:]))[-MAX_TAIL_CHARS:]


def build(verify, files, log_lines_of=run_log_lines, job_lines_of=job_log_lines, known=None):
    repo = verify["repo"]
    runs, checks = verify.get("runs") or [], verify.get("check_failures") or []
    names = []
    for entry in runs + checks:
        names += [n for n in (entry.get("failed") or {}) if n not in names]
    limit = MAX_EXCERPT_CHARS // max(1, len(names))
    excerpted = {}

    def failures(run_id, failed, where):
        """One excerpt per spec for the whole round; a spec that failed again points at its first excerpt."""
        out, lines = {}, None
        for name, message in failed.items():
            item = {"failure_message": cut_message(redact(message)), "job_log_excerpt": ""}
            if name in excerpted:
                item["same_as"] = excerpted[name]
            else:
                if lines is None:
                    lines = log_lines_of(repo, run_id) if run_id else []
                excerpt = excerpt_for(lines, name, limit) if lines else ""
                item["job_log_excerpt"] = excerpt
                if excerpt:
                    excerpted[name] = where
            out[name] = item
        return out

    runs_out = []
    firsts = {f["n"]: f for f in verify.get("runs_rerun") or []}
    for r in runs:
        entry = {"n": r["n"], "id": r["id"], "url": r["url"], "status": r["status"], "conclusion": r["conclusion"],
                 "passed": r["passed"], "suite_failures": [redact(s) for s in r.get("suite_failures") or []],
                 "note": r.get("note", ""), "failed": failures(r["id"], r.get("failed") or {}, f"run {r['n']}")}
        if r.get("skipped_because"):
            entry["skipped_because"] = {n: redact(why) for n, why in r["skipped_because"].items()}
        if r.get("lost_twice"):
            entry["lost_twice"] = True
            if r.get("never_ran"):
                entry["never_ran"] = list(r["never_ran"])
        if r.get("lost_apart"):
            entry["lost_apart"] = r["lost_apart"]
        first = firsts.get(r["n"])
        if first and first.get("id") != r["id"]:  # this run is the second attempt: the first is named too
            entry["first_attempt"] = {"id": first.get("id"), "url": first.get("url") or "", "failed": list(first.get("failed") or [])}
            if first.get("targets"):
                entry["first_attempt"]["targets"] = first["targets"]
        elif first and first.get("lost_retry"):  # this first attempt stands: its re-run never reached the fixed spec
            again = first["lost_retry"]
            entry["second_attempt"] = {"id": again.get("id"), "url": again.get("url") or "", "failed": list(again.get("failed") or [])}
        if r.get("note") == BUILD_FAILED and r["id"]:
            entry["log_tail"] = tail(log_lines_of(repo, r["id"]))
        runs_out.append(entry)
    checks_out = []
    for c in checks:
        entry = {"name": c["name"], "url": c["url"], "run_id": c["run_id"],
                 "suite_failures": [redact(s) for s in c.get("suite_failures") or []], "annotations": c.get("annotations") or [],
                 "failed": failures(c["run_id"], c.get("failed") or {}, f"check {c['name']}")}
        if not entry["failed"] and not informative(entry["annotations"]) and c.get("job_id"):
            entry["log_tail"] = tail(job_lines_of(repo, c["job_id"]))
        checks_out.append(entry)
    return {
        "mode": "revise",
        "known": {name: known_for(known, name) for name in sorted(set(verify.get("targets") or []) | {n for r in runs for n in (r.get("targets") or {})})},
        "repo": repo,
        "test_roots": list(test_roots()),
        "round": verify["round"],
        "filter": verify["filter"],
        "pr": {"number": verify["pr"], "url": verify["url"], "branch": verify["branch"], "head_sha": verify["head_sha"],
               "base_sha": verify.get("base_sha", ""), "author": verify.get("author", ""), "files": files},
        "verification": {"verdict": verify["verdict"], "lint": verify.get("lint") or [], "runs": runs_out, "pr_checks_failed": checks_out},
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--verify", required=True, help="verify.json from verify_fix.py")
    ap.add_argument("--known", help="known.json from known_issues.py for the PR's specs; a missing file means nothing was looked up")
    ap.add_argument("--schema", default=os.path.join(os.path.dirname(__file__), "output-schema.json"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--github-output")
    args = ap.parse_args()
    with open(args.verify) as f:
        verify = json.load(f)
    files = verify.get("files") or pr_files(verify["repo"], verify["pr"])
    known = None
    if args.known:  # the lookup ran before this step: a file that is missing or cut reads as a lookup that reached no spec
        known = {"specs": {}}
        if not os.path.exists(args.known):
            print("::warning::known.json is missing, the specs count as not looked up", file=sys.stderr)
    if args.known and os.path.exists(args.known):
        try:
            with open(args.known) as f:
                known = json.load(f)
        except ValueError as e:
            print(f"::warning::known.json could not be read, the specs count as not looked up: {e}", file=sys.stderr)
            known = {"specs": {}}
    data = build(verify, files, known=known)
    with open(args.out, "w") as f:
        json.dump(data, f, indent=2)
    with open(args.schema) as f:
        schema = json.dumps(json.load(f), separators=(",", ":"))
    if args.github_output:
        write_output(args.github_output, "schema", schema)
        write_output(args.github_output, "prompt", prompt(verify.get("repo") or "loft-sh/loft-enterprise"))
        write_output(args.github_output, "input-file", args.out)
    failed = sum(len(r["failed"]) for r in data["verification"]["runs"]) + sum(len(c["failed"]) for c in data["verification"]["pr_checks_failed"])
    print(f"wrote {args.out}: round {data['round']}, {failed} failed spec entries, lint lines {len(data['verification']['lint'])}", file=sys.stderr)


if __name__ == "__main__":
    main()
