#!/usr/bin/env python3
"""Ticket mode, after the reruns: the final word on the ticket. A quiet spec whose evidence runs all passed is
outdated; one that failed again is active. The verdicts decided before any run stand as they are."""

import argparse
import glob
import json
import os
import sys

from collect_nightly import FAIL_STATES, write_output

FINAL = {"outdated": "the ticket can close", "active": "the test still fails", "fixed": "the ticket can close",
         "gone": "the ticket can close", "in-flight": "a PR is already open", "ambiguous": "a person or the agent picks the spec",
         "not-found": "the ticket needs a `Spec:` line", "not-covered": "another repository, not covered yet", "quiet": "no evidence either way",
         "not-running": "the nightly does not run the test, a person decides whether it should"}


def evidence(reruns, repeat):
    runs = reruns.get("runs") or []
    states = [st for per_spec in (reruns.get("summary") or {}).values() for st in per_spec]
    failed = sum(1 for st in states if st in FAIL_STATES)
    passed = sum(1 for st in states if st == "passed")
    return {"head_sha": reruns.get("head_sha", ""), "runs": [{"n": r.get("n"), "id": r.get("id"), "url": r.get("url"), "conclusion": r.get("conclusion"), "specs": r.get("specs", {})} for r in runs],
            "failed": failed, "passed": passed, "passes_per_run": repeat + 1, "hint": reruns.get("hint", "unavailable"), "note": reruns.get("note", ""), "reason": reruns.get("reason", ""),
            "reason_code": reruns.get("reason_code", ""), "lane_exclusions": reruns.get("lane_exclusions") or []}


def final_verdict(groups, reruns):
    """`groups` from ticket_group.py, `reruns` from rerun_specs.py when the pipeline ran any."""
    v = dict(groups["verdict"])
    group = (groups.get("selected") or [None])[0]
    repeat = int((group or {}).get("repeat") or 0)
    ev = evidence(reruns, repeat) if reruns else None
    if v["verdict"] == "quiet" and ev and ev["hint"] == "not-needed":
        v["reason"] += f"; no evidence run, {ev['reason']}"
    elif v["verdict"] == "quiet" and ev:
        sha = ev["head_sha"][:12]
        planned = int((group or {}).get("reruns") or 0) * len((group or {}).get("specs") or [])
        if ev["failed"] > 0 and not ev["lane_exclusions"]:
            v["verdict"] = "active"
            v["reason"] += f"; failed in {ev['failed']} of {planned} evidence runs at `{sha}`"
        elif planned and ev["passed"] == planned and not ev["lane_exclusions"]:
            v["verdict"] = "outdated"
            v["reason"] += f"; all {planned} evidence runs at `{sha}` passed, {ev['passes_per_run']} passes each"
        else:
            v["reason"] += f"; the evidence is incomplete, {ev['passed']} of {planned} runs passed and the rest gave no result" + (f" ({ev['reason']})" if ev["reason"] and ev["hint"] == "unavailable" else "")
    elif v["verdict"] == "active" and ev and ev["hint"] not in ("not-needed", "unavailable"):
        v["reason"] += f"; reruns at `{ev['head_sha'][:12]}`: {ev['hint']}"
    v["meaning"] = FINAL.get(v["verdict"], "")
    v["evidence"] = ev
    v["ticket"] = groups.get("ticket")
    v["spec"] = groups.get("spec")
    return v


def write_summary(path, v):
    t = v.get("ticket") or {}
    lines = ["", f"### Verdict for [{t.get('id', '?')}]({t.get('url', '')}): **{v['verdict']}**", "", f"- {v['reason']}", f"- Meaning: {v['meaning']}"]
    if v.get("spec"):
        lines.append(f"- Spec: {v['spec']['full_name']}")
    if v.get("pr"):
        lines.append(f"- PR: [#{v['pr']['number']}]({v['pr']['url']})")
    for r in (v.get("evidence") or {}).get("runs") or []:
        states = ", ".join(f"{name.split(' ')[-1]}: {st}" for name, st in r["specs"].items()) or "no state"
        link = f"[{r['id']}]({r['url']})" if r.get("id") else "not found"
        lines.append(f"- Evidence run {r['n']}: {link}, {r['conclusion']}: {states}")
    if (v.get("evidence") or {}).get("note"):
        lines.append(f"- Note: {v['evidence']['note']}")
    with open(path, "a") as f:
        f.write("\n".join(lines) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--groups", required=True, help="groups.json from ticket_group.py")
    ap.add_argument("--reruns-dir", help="where the rerun artifacts were downloaded; the first reruns.json counts")
    ap.add_argument("--reruns", help="one reruns.json instead of a directory")
    ap.add_argument("--out", required=True)
    ap.add_argument("--github-output")
    ap.add_argument("--summary")
    args = ap.parse_args()
    with open(args.groups) as f:
        groups = json.load(f)
    path = args.reruns
    if not path and args.reruns_dir:
        found = sorted(glob.glob(os.path.join(args.reruns_dir, "flake-autopilot-reruns-*", "reruns.json")))
        path = found[0] if found else None
    reruns = None
    if path and os.path.exists(path):
        with open(path) as f:
            reruns = json.load(f)
    v = final_verdict(groups, reruns)
    with open(args.out, "w") as f:
        json.dump(v, f, indent=2)
    if args.github_output:
        write_output(args.github_output, "verdict", v["verdict"])
    if args.summary:
        write_summary(args.summary, v)
    print(f"wrote {args.out}: {(v.get('ticket') or {}).get('id')} is {v['verdict']}", file=sys.stderr)


if __name__ == "__main__":
    main()
