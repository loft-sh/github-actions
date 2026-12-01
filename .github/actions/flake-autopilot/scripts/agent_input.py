#!/usr/bin/env python3
"""Build the flake fixer agent's input for one group of failed specs.
The agent reads code through GitHub MCP only, so the failure evidence, job log lines included, travels in this file."""

import argparse
import json
import os
import re
import subprocess
import sys

from collect_nightly import gh_api, redact, repo_name, shares, write_output

ANSI = re.compile(r"\x1b\[[0-9;]*m")
TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T[0-9:.]+Z ?")
SEPARATOR = re.compile(r"^-{20,}$")
# Ginkgo writes the failed node's type into the spec's header line, at the container that holds the node.
NODE_MARKER = re.compile(
    r"\[(?:It|(?:Just|Synchronized|Report)?(?:Before|After)(?:All|Each|Suite)|DeferCleanup \((?:Suite|All|Each)\))\] "
)
STATE_LINE = re.compile(r"^\S{1,3} (?:\[[A-Z]+\] )?\[[0-9.]+ seconds\]$")
MAX_BLOCKS = 3
MAX_BLOCK_LINES = 400
MAX_RAW_BLOCK_LINES = 4000  # a block with no separator after it (a cut-off log) stops here before the head-and-tail cut
# The whole group's excerpts share this budget: the agent re-emits the input through its write tool.
MAX_GROUP_EXCERPT_CHARS = 60000  # job-log excerpts and report entries of a group's specs, in all: the lead retypes the input byte for byte

PROMPT_TEMPLATE = (
    "A spec of the {repo} nightly e2e run failed. The input is one group of failed "
    "specs with their history over the last nightly runs and the lines each one printed in the "
    "job log. Follow your instructions: investigate, decide whether this is a flaky test, a "
    "product bug, unclear, or infra, act accordingly, and return only the JSON object your "
    "output schema describes. Each spec carries `known`: the Linear issues and the bot's earlier pull requests the "
    "workflow found for it, in every team and every state, some about the spec itself and some only about its file "
    "or its error; `matched` and `flags` say which. Read them before you decide."
)


RELEASE_PROMPT = (
    " This run is a release run: a person asked about a nightly on `{ref}` of the `{branch}` release line, see "
    "`release` in the input. Triage only: do not create a branch, push a file, open a pull request or file an issue. "
    "Classify the failure, put a fix for this failure that already exists on main or on the release branch in `fixed_by` "
    "and an issue that already tracks it in `ticket_url`, and say in `reason` what a fix would change. An older pull "
    "request for another failure of this spec is context for `reason`, never `fixed_by`."
)


def clean(line):
    return TIMESTAMP.sub("", ANSI.sub("", line)).rstrip()


def is_header(line, full_name):
    """The spec's header line, whichever node failed: its full name once the node marker is removed, then the labels."""
    rest = NODE_MARKER.sub("", line)
    return rest == full_name or rest.startswith(full_name + " [")


def spec_blocks(log_lines, full_name):
    """Every block the spec printed, one per attempt: its state line and header, down to the next separator."""
    blocks = []
    i = 0
    while i < len(log_lines) and len(blocks) < MAX_BLOCKS:
        if is_header(log_lines[i], full_name):
            block = [log_lines[i - 1]] if i > 0 and STATE_LINE.match(log_lines[i - 1]) else []
            while i < len(log_lines) and not SEPARATOR.match(log_lines[i]) and len(block) < MAX_RAW_BLOCK_LINES:
                block.append(log_lines[i])
                i += 1
            if len(block) > MAX_BLOCK_LINES:  # head and tail: the failure and the lines before it are at the end
                head = MAX_BLOCK_LINES // 4
                block = block[:head] + [f"[... {len(block) - MAX_BLOCK_LINES} lines cut ...]"] + block[-(MAX_BLOCK_LINES - head):]
            blocks.append("\n".join(block))
        i += 1
    return blocks


def cut(text, limit):
    """`text` within `limit`: its head, a marker, and its tail. The failure and the lines just before it are at the
    end of a block, so a head-only cut lost exactly what decides the case."""
    if len(text) <= limit:
        return text
    head = limit // 4
    return text[:head] + f"\n[... {len(text) - limit} chars cut ...]\n" + text[-(limit - head):]


def excerpt_for(log_lines, full_name, limit=MAX_GROUP_EXCERPT_CHARS):
    return cut(redact("\n\n[next attempt]\n\n".join(spec_blocks(log_lines, full_name))), limit)


def entries_for(entries, limit):
    """The spec's report entries within `limit` chars in all: a short entry stays whole, a long one gets what the
    shorter ones left."""
    texts = [e.get("text", "") for e in entries]
    return [{"name": e.get("name", ""), "text": cut(t, s)} for e, t, s in zip(entries, texts, shares([len(t) for t in texts], limit))]


def ginkgo_job(nightly):
    jobs = (nightly.get("latest_run") or {}).get("jobs") or []
    return next((j for j in jobs if "ginkgo" in j["name"].lower()), jobs[0] if jobs else None)


def no_reruns(skipped, release=False):
    why = "reruns skipped by the dispatch input" if skipped else "no rerun result reached this job"
    if release:
        why = "a release run gets no reruns"
    return {"hint": "unavailable", "reason": why, "runs": [], "summary": {}}


def prompt(repo, release=None):
    """The prompt for a run on `repo` (`owner/name`): it names the repository, and a release run is told it is triage only."""
    told = PROMPT_TEMPLATE.format(repo=repo_name(repo))
    return told + (RELEASE_PROMPT.format(ref=release.get("ref"), branch=release.get("branch")) if release else "")


def known_for(known, full_name):
    """What the workflow found for the spec before the agent was called, or that it looked nothing up."""
    if not known:
        return {"issues": [], "prs": [], "flags": {}, "note": "no lookup ran"}
    k = (known.get("specs") or {}).get(full_name) or {}
    if not k:  # the lookup never reached this spec: its flags say nothing either way
        return {"issues": [], "prs": [], "flags": {"linear_failed": True}, "note": "the spec was not looked up"}
    return {"issues": k.get("issues") or [], "prs": k.get("prs") or [], "flags": k.get("flags") or {}, "note": "; ".join(k.get("errors") or [])}


def in_release_run(prs, rel):
    """The spec's earlier pull requests, each merged one with `in_release_run`: whether the commit the release run
    tested has its change. Left out when that could not be read."""
    out = []
    for pr in prs:
        state = rel.fix_state(("pr", pr["number"]))["state"] if pr.get("state") == "merged" and pr.get("number") else "unknown"
        out.append(pr if state in ("unknown", "not-merged") else {**pr, "in_release_run": state == "in-run"})
    return out


def build(group, nightly, log_text, reruns=None, reruns_skipped=False, known=None, rel=None):
    """`rel` is the release line of a release run, see release_line.ReleaseLine; None for a run on main."""
    run = nightly.get("latest_run") or {}
    release = run.get("release") or {}
    lines = [clean(line) for line in log_text.splitlines()] if log_text else []
    budget = MAX_GROUP_EXCERPT_CHARS // max(1, len(group["specs"]))  # one budget per spec for the excerpt and the entries together
    # The entries stay in nightly.json, a file: the group travels through the job matrix as one string, which Linux caps.
    entries_of = {f.get("full_name"): f.get("report_entries") or [] for f in nightly.get("failures") or []}
    specs = []
    for spec in group["specs"]:
        entry = dict(spec)
        entries = entries_of.get(spec["full_name"], [])
        excerpt = excerpt_for(lines, spec["full_name"], budget // 2 if entries else budget) if lines else ""
        entry["job_log_excerpt"] = excerpt
        entry["report_entries"] = entries_for(entries, max(0, budget - len(excerpt)))
        entry["known"] = known_for(known, spec["full_name"])
        if rel:
            entry["known"]["prs"] = in_release_run(entry["known"]["prs"], rel)
        specs.append(entry)
    data = {
        "repo": nightly.get("repo", "loft-sh/loft-enterprise"),
        "nightly_run": {
            "id": run.get("run_id"),
            "url": run.get("url"),
            "head_sha": run.get("head_sha"),
            "created_at": run.get("created_at"),
            "counts": run.get("counts"),
        },
        "group": {"label": group["label"], "filter": group.get("filter", ""), **({"spec": group["spec"]} if group.get("spec") else {})},
        "reruns": reruns or no_reruns(reruns_skipped, bool(release)),
        "specs": specs,
        "window": [
            {"run_id": w["run_id"], "created_at": w["created_at"], "head_sha": w["head_sha"], "url": w["url"]}
            for w in nightly.get("window", [])
        ],
    }
    if nightly.get("ticket"):
        data["ticket"] = nightly["ticket"]
    if release:
        data["release"] = release
    return data


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--group-json", required=True, help="one entry of select_groups.py's selected list")
    ap.add_argument("--nightly", required=True, help="nightly.json from collect_nightly.py")
    ap.add_argument("--job-log", help="job log text file; default fetches the ginkgo job's log with gh")
    ap.add_argument("--reruns", help="reruns.json from rerun_specs.py; a missing file means no reruns ran")
    ap.add_argument("--reruns-skipped", default="false", help="'true' when the dispatch skipped the reruns")
    ap.add_argument("--known", help="known.json from known_issues.py; a missing file means nothing was looked up")
    ap.add_argument("--schema", default=os.path.join(os.path.dirname(__file__), "output-schema.json"))
    ap.add_argument("--out", required=True)
    ap.add_argument("--github-output")
    args = ap.parse_args()

    group = json.loads(args.group_json)
    with open(args.nightly) as f:
        nightly = json.load(f)
    if args.job_log:
        with open(args.job_log, errors="replace") as f:
            log_text = f.read()
    else:
        job = ginkgo_job(nightly)
        try:
            log_text = gh_api(f"repos/{nightly['repo']}/actions/jobs/{job['job_id']}/logs", binary=True).decode("utf-8", errors="replace") if job else ""
        except subprocess.CalledProcessError as e:  # the agent still runs, on the report's failure text alone
            detail = redact((e.stderr or b"").decode("utf-8", errors="replace").strip())[:300]
            print(f"::warning::job log unavailable, sending no excerpts: {e}: {detail}", file=sys.stderr)
            log_text = ""

    reruns = None
    if args.reruns and os.path.exists(args.reruns):
        with open(args.reruns) as f:
            reruns = json.load(f)
    known = None
    if args.known:  # the lookup ran before this step: a file that is missing or cut reads as a lookup that reached no spec
        known = {"specs": {}}
        if not os.path.exists(args.known):
            print("::warning::known.json is missing, the specs count as not looked up", file=sys.stderr)
    if args.known and os.path.exists(args.known):
        try:
            with open(args.known) as f:
                known = json.load(f)
        except ValueError as e:  # a lookup cut mid-write reads like a lookup that never reached the specs
            print(f"::warning::known.json could not be read, the specs count as not looked up: {e}", file=sys.stderr)
            known = {"specs": {}}
    release = (nightly.get("latest_run") or {}).get("release")
    rel = None
    if release:
        from release_line import ReleaseLine
        rel = ReleaseLine(nightly["repo"], release, nightly["latest_run"]["head_sha"])
    data = build(group, nightly, log_text, reruns, args.reruns_skipped == "true", known, rel)
    with open(args.out, "w") as f:
        json.dump(data, f, indent=2)
    with open(args.schema) as f:
        schema = json.dumps(json.load(f), separators=(",", ":"))
    if args.github_output:
        write_output(args.github_output, "schema", schema)
        write_output(args.github_output, "prompt", prompt(data["repo"], release))
        write_output(args.github_output, "input-file", args.out)
    found = sum(1 for s in data["specs"] if s["job_log_excerpt"])
    print(f"wrote {args.out}: {len(data['specs'])} specs, log excerpts for {found}", file=sys.stderr)


if __name__ == "__main__":
    main()
