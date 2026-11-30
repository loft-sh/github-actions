#!/usr/bin/env python3
"""Ticket mode, when the ticket's text fits several specs: ask the fixer which one the run should work on, and take
its answer only when it names one of those specs and is sure. Otherwise the ticket stays ambiguous and its answer
asks a person, with the fixer's reason."""

import argparse
import json
import os
import sys

from collect_nightly import redact, redact_values, repo_name, write_output

PROMPT_TEMPLATE = (
    "A person asked the flake fixer about a flaky-test ticket whose text fits several specs of the {repo} "
    "nightly e2e run. The input is the ticket and those specs. Follow your instructions for a pick: say which one "
    "spec the run should work on, or none, and return only the JSON object your output schema describes."
)
MAX_DESCRIPTION_CHARS = 20000


def prompt(repo):
    """The prompt for a pick in `repo` (`owner/name`): it names the repository."""
    return PROMPT_TEMPLATE.format(repo=repo_name(repo))
MAX_REASON_CHARS = 300


def askable(result):
    """Several matches, and all of them in hand: past the resolver's cap the fixer would pick from a cut list."""
    return result.get("status") == "many" and result.get("match_count") == len(result.get("matches") or [])


def build(result, repo, head_sha):
    t = result["ticket"]
    return {
        "mode": "pick",
        "repo": repo,
        "head_sha": head_sha,
        "nights": len(result.get("window") or []),
        "ticket": {"id": t["id"], "url": t.get("url"), "title": t.get("title", ""), "description": (t.get("description") or "")[:MAX_DESCRIPTION_CHARS]},
        "candidates": [
            {"full_name": m["full_name"], "file": m.get("file"), "line": m.get("line"), "labels": m.get("labels", []),
             "fails_in_window": m["fails_in_window"], "passes_in_window": m["passes_in_window"],
             "last_failed": ((m.get("last_failed") or {}).get("created_at") or "")[:10]}
            for m in result["matches"]
        ],
    }


def parse(text):
    """The fixer's pick with every string redacted, or None with the reason it is not usable."""
    try:
        data = json.loads(text or "")
    except json.JSONDecodeError as e:
        return None, f"the answer is not JSON: {e}"
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ("spec", "confidence", "reason")):
        return None, "the answer lacks spec, confidence or reason"
    return redact_values(data), ""


def take(result, pick):
    """(the result the run goes on with, one line on what happened). A sure pick of a candidate becomes the ticket's
    one spec; anything else leaves the ticket ambiguous, with the fixer's reason, and its guess when it named one."""
    out = dict(result)
    if not pick:
        return out, "no usable pick, the ticket stays ambiguous"
    match = next((m for m in result["matches"] if m["full_name"] == pick["spec"]), None)
    if pick["spec"] and not match:
        return out, "the fixer named a spec that is not among the matches, the ticket stays ambiguous"
    if match and pick["confidence"] == "verified":
        out.update(status="one", matched_by="pick", spec=dict(match, picked={"from": result["match_count"], "reason": pick["reason"]}))
        return out, f"the fixer picked `{match['full_name']}`: {pick['reason']}"
    out["pick_reason"] = pick["reason"]
    if match:
        out["pick_guess"] = match["full_name"]
        return out, f"the fixer only guessed `{match['full_name']}`, the ticket stays ambiguous: {pick['reason']}"
    return out, f"the fixer picked none, the ticket stays ambiguous: {pick['reason']}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", "loft-sh/loft-enterprise"))
    ap.add_argument("--ticket", required=True, help="ticket.json from ticket_spec.py; --apply rewrites it")
    ap.add_argument("--head-sha", default="", help="main's head, where the fixer reads the candidates")
    ap.add_argument("--out", help="where the fixer's input goes")
    ap.add_argument("--schema", default=os.path.join(os.path.dirname(__file__), "pick-schema.json"))
    ap.add_argument("--apply", action="store_true", help="take the fixer's answer instead of building its input")
    ap.add_argument("--conclusion", default="", help="--apply: ai-step conclusion output")
    ap.add_argument("--result-file", default="", help="--apply: ai-step result-file output")
    ap.add_argument("--reason", default="", help="--apply: ai-step reason output, why the step did not succeed")
    ap.add_argument("--github-output")
    ap.add_argument("--summary")
    args = ap.parse_args()
    with open(args.ticket) as f:
        result = json.load(f)

    if not args.apply:
        ask = askable(result)
        if ask:
            with open(args.out, "w") as f:
                json.dump(build(result, args.repo, args.head_sha), f, indent=2)
            with open(args.schema) as f:
                schema = json.dumps(json.load(f), separators=(",", ":"))
        if args.github_output:
            write_output(args.github_output, "ask", "true" if ask else "false")
            if ask:
                write_output(args.github_output, "schema", schema)
                write_output(args.github_output, "prompt", prompt(args.repo))
                write_output(args.github_output, "input-file", args.out)
        print(f"{result['ticket']['id']}: " + (f"asking the fixer to pick among {len(result['matches'])} specs" if ask else "nothing to pick"), file=sys.stderr)
        return

    said = " ".join(redact(args.reason).split())[:MAX_REASON_CHARS]
    pick, why = None, f"the fixer step concluded {args.conclusion or 'nothing'}" + (f": {said}" if said else "")
    if args.conclusion == "success":
        text = ""
        if args.result_file and os.path.isfile(args.result_file):
            with open(args.result_file) as f:
                text = f.read()
        pick, why = parse(text)
    new, line = take(result, pick)
    if not pick:
        line = f"{line} ({why})"
    with open(args.ticket, "w") as f:
        json.dump(new, f, indent=2)
    if args.github_output:
        write_output(args.github_output, "spec-status", new["status"])
    if args.summary:
        with open(args.summary, "a") as f:
            f.write(f"\n### Pick\n\n- {line}\n")
    print(f"{result['ticket']['id']}: {line}", file=sys.stderr)


if __name__ == "__main__":
    main()
