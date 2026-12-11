#!/usr/bin/env python3
"""Read the flake fixer agent's answer as data, record it, and label a PR it opened.
The answer is untrusted: only schema fields are read, and a PR URL must point at a pull request of this repository."""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile

from collect_nightly import redact, redact_values, write_output
from known_issues import stamp_specs, stamped, with_requester
from select_groups import BOT_BRANCH_PREFIX, is_bot, names_spec, own_spec_text

CLASSIFICATIONS = {"flaky", "bug", "unclear", "infra"}
ACTIONS = {"pr", "ticket", "none"}
TICKET_URL = re.compile(r"^https://linear\.app/loft/issue/[A-Z]+-\d+(?:/[A-Za-z0-9-]*)?$")


def pr_url_pattern(repo):
    return re.compile(rf"^https://github\.com/{re.escape(repo)}/pull/(\d+)$")


def parse(result_text):
    """The schema-conforming answer, or None with a reason when it is not usable."""
    try:
        data = json.loads(result_text or "")
    except json.JSONDecodeError as e:
        return None, f"result is not JSON: {e}"
    if not isinstance(data, dict):
        return None, "result is not a JSON object"
    for key in ("classification", "action_taken", "escalated", "reason"):
        if key not in data:
            return None, f"result lacks '{key}'"
    if not isinstance(data["classification"], str) or data["classification"] not in CLASSIFICATIONS:
        return None, "unknown classification"
    if not isinstance(data["action_taken"], str) or data["action_taken"] not in ACTIONS:
        return None, "unknown action_taken"
    if not isinstance(data["escalated"], bool):
        return None, "escalated is not a boolean"
    for key in ("pr_url", "ticket_url", "fixed_by", "unsure", "differs_from_ticket"):
        if not isinstance(data.get(key), str):
            data[key] = ""
    return data, ""


def unsure_of(data):
    """What the fixer is not sure about, on one line: its `unsure`, or its reason when it only marked the answer a
    guess. Empty when it is sure."""
    text = data.get("unsure") or (data.get("reason") if data.get("confidence") == "guess" else "")
    return " ".join(text.split()) if isinstance(text, str) else ""


def pr_facts(repo, number):
    """The PR's branch, author, draft flag and state, from one `gh pr view`."""
    out = subprocess.run(["gh", "pr", "view", str(number), "--repo", repo, "--json", "headRefName,author,isDraft,state"],
                         check=True, capture_output=True, text=True)
    return json.loads(out.stdout or "{}")


def bot_draft(facts):
    """True for the bot's own open draft on its branch prefix. The agent may name any PR number, and a person's PR can
    share the prefix, so the branch alone does not say whose PR it is."""
    return (str(facts.get("headRefName") or "").startswith(BOT_BRANCH_PREFIX) and is_bot((facts.get("author") or {}).get("login"))
            and bool(facts.get("isDraft")) and facts.get("state") == "OPEN")


def label_bot_pr(repo, number, label):
    """Label the PR only when it is the bot's own open draft on its branch prefix."""
    if not bot_draft(pr_facts(repo, number)):
        return False
    subprocess.run(["gh", "pr", "edit", str(number), "--repo", repo, "--add-label", label], check=True, capture_output=True, text=True)
    return True


def load_json(path):
    """A JSON file, or nothing when it is missing or cut."""
    if not path or not os.path.isfile(path):
        return {}
    try:
        with open(path) as f:
            return json.load(f) or {}
    except ValueError:
        return {}


def specs_to_stamp(input_specs, nightly):
    """The group's specs with the nightly's whole failure each, from nightly.json; without it the agent's cut copy stays."""
    whole = {f.get("full_name"): f.get("failure_message") for f in (nightly or {}).get("failures") or [] if f.get("full_name")}
    return [{**s, "failure_message": whole.get(s.get("full_name")) or s.get("failure_message") or ""} for s in input_specs]


def stamp_pr(repo, number, specs, requester=""):
    """Append the search terms and the nightly's failure, as the verification reads it, of the specs the PR names under
    `## Spec` to its body as a hidden block, so a revision's lookup and verification have the nightly's own. The group's other specs are not the PR's:
    they would become targets its runs must pass.
    In a ticket run the person who asked is stamped too, before the verification starts, so its replies on the ticket
    can mention them. Returns what was stamped."""
    if not specs and not requester:
        return []
    body = subprocess.run(["gh", "pr", "view", str(number), "--repo", repo, "--json", "body", "--jq", ".body"],
                          check=True, capture_output=True, text=True).stdout
    own = own_spec_text(body)
    specs = [s for s in specs if names_spec(own, s["full_name"])]
    new = stamped(body, specs) if specs else body
    marked = with_requester(new, requester) if requester else new
    done = (["search terms"] if specs else []) + (["requester"] if marked != new else [])
    if not done:
        return []
    with tempfile.NamedTemporaryFile("w", suffix=".md", delete=False) as f:
        f.write(marked)
        path = f.name
    try:
        subprocess.run(["gh", "pr", "edit", str(number), "--repo", repo, "--body-file", path], check=True, capture_output=True, text=True)
    finally:
        os.unlink(path)
    return done


def release_guard(data):
    """A release run opens nothing. An answer that says it opened a pull request or filed a ticket is recorded as no
    action with what it claimed in `guard`, so nothing is labelled or verified and the report asks a person to look."""
    if data["action_taken"] == "none":
        return data
    claimed = data["pr_url"] if data["action_taken"] == "pr" else data["ticket_url"]
    guard = f"answered `{data['action_taken']}`" + (f" with {claimed[:200]}" if claimed else "")
    return {**data, "action_taken": "none", "escalated": True, "pr_url": "", "ticket_url": "", "guard": guard}


def summary_lines(group_label, conclusion, reason, data, pr_number, pr_note=""):
    lines = ["", f"### Flake fixer: `{group_label}`", ""]
    if conclusion != "success":
        lines.append(f"- Agent step concluded `{conclusion}`: {reason or 'no reason given'}")
        return lines
    if data is None:
        lines.append(f"- Agent answered, but the answer was not usable: {reason}")
        return lines
    lines.append(f"- Classification: **{data['classification']}**, action: **{data['action_taken']}**, escalated: {str(data['escalated']).lower()}")
    if data.get("guard"):
        lines.append(f"- Release run, triage only: the fixer {data['guard']}. Recorded as no action, a person should check that nothing was opened.")
    if data.get("root_cause"):
        lines.append(f"- Root cause: {data['root_cause']}")
    lines.append(f"- Reason: {data['reason']}")
    if data.get("confidence"):
        lines.append(f"- Confidence: {data['confidence']}")
    if unsure_of(data):
        lines.append(f"- Not sure: {unsure_of(data)}")
    if data.get("second_opinion") and data["second_opinion"] != "none":
        lines.append(f"- Second opinion: {data['second_opinion']}")
    for item in data.get("evidence") or []:
        if isinstance(item, str):
            lines.append(f"  - {item}")
    if pr_number:
        lines.append(f"- PR: {data['pr_url']}" + (f" ({pr_note})" if pr_note else ""))
    elif data["pr_url"]:
        lines.append(f"- PR URL returned but not a pull request of this repository, ignored: `{data['pr_url'][:200]}`")
    if data["ticket_url"] and TICKET_URL.match(data["ticket_url"]):
        lines.append(f"- Ticket: {data['ticket_url']}")
    elif data["ticket_url"]:
        lines.append(f"- Ticket URL returned but not a Linear issue link, ignored: `{data['ticket_url'][:200]}`")
    if data.get("fixed_by"):
        lines.append(f"- Already covered by: `{data['fixed_by'][:200]}`")
    return lines


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default=os.environ.get("GITHUB_REPOSITORY", "loft-sh/loft-enterprise"))
    ap.add_argument("--group-label", required=True)
    ap.add_argument("--conclusion", required=True, help="ai-step conclusion output")
    ap.add_argument("--reason", default="", help="ai-step reason output")
    ap.add_argument("--result-file", default="", help="ai-step result-file output (unset when the step was skipped)")
    ap.add_argument("--save", help="write the raw answer to this file for the artifact")
    ap.add_argument("--label", default="flake-autopilot")
    ap.add_argument("--no-label", action="store_true", help="do not call gh (tests)")
    ap.add_argument("--known", help="known.json of the run: the specs' search terms are stamped on the PR for its revisions")
    ap.add_argument("--input", help="the agent input of this group: the specs to stamp")
    ap.add_argument("--ticket", help="ticket.json of a run a person started from a ticket: who asked is stamped on the PR")
    ap.add_argument("--nightly", help="nightly.json of the run: each spec's whole failure, stamped on the PR as the verification reads it")
    ap.add_argument("--summary")
    ap.add_argument("--github-output", help="write pr-number here, empty when the answer opened no PR of this repository")
    args = ap.parse_args()
    args.reason = redact(args.reason)

    result_text = ""
    if args.result_file and os.path.isfile(args.result_file):
        with open(args.result_file) as f:
            result_text = f.read()
    data, reason = (None, "")
    if args.conclusion == "success":
        data, reason = parse(result_text) if args.result_file else (None, "ai-step gave no result file")
    # The agent quotes log lines and nothing downstream masks them: redact every string of the parsed
    # answer, so the JSON stays valid; only an unparsable answer is redacted as raw text.
    data = redact_values(data) if data else data
    if data and (load_json(args.nightly).get("latest_run") or {}).get("release"):
        data = release_guard(data)
    pr_number, pr_note, accepted, rejected = None, "", True, ""
    if data and data["pr_url"] and data["action_taken"] == "pr":
        m = pr_url_pattern(args.repo).match(data["pr_url"])
        if m:
            pr_number = int(m.group(1))
            if not args.no_label:
                labelled = False
                try:
                    labelled = label_bot_pr(args.repo, pr_number, args.label)
                    pr_note = f"labelled `{args.label}`" if labelled else f"not the bot's open draft on a `{BOT_BRANCH_PREFIX}` branch, left alone"
                    rejected = "" if labelled else "not the bot's open draft on its branch"
                except subprocess.CalledProcessError as e:  # the summary and the exit code still come from the answer
                    pr_note, rejected = f"label step failed: {(e.stderr or str(e)).strip()[:200]}", "the label step failed"
                accepted = labelled
                requester = str((load_json(args.ticket).get("ticket") or {}).get("requester") or "")
                if labelled and (args.input or requester):
                    try:
                        specs = specs_to_stamp(load_json(args.input).get("specs") or [], load_json(args.nightly))
                        done = stamp_pr(args.repo, pr_number, stamp_specs(load_json(args.known), specs), requester)
                        if done:
                            pr_note += f", {' and '.join(done)} stamped"
                    except subprocess.CalledProcessError as e:
                        pr_note += f"; stamp failed: {(e.stderr or str(e)).strip()[:200]}"

    if data and pr_number and not args.no_label:
        data["pr_accepted"] = accepted
        if not accepted:
            data["pr_rejected"] = rejected
    if args.save:
        with open(args.save, "w") as f:
            f.write(json.dumps(data, indent=2) if data else redact(result_text))

    if args.summary:
        with open(args.summary, "a") as f:
            f.write("\n".join(summary_lines(args.group_label, args.conclusion, args.reason or reason, data, pr_number, pr_note)) + "\n")
    if args.github_output:
        write_output(args.github_output, "pr-number", str(pr_number or "") if accepted else "")

    if args.conclusion != "success":
        print(f"agent step concluded {args.conclusion}: {args.reason}", file=sys.stderr)
        sys.exit(1)
    if data is None:
        print(f"unusable answer: {reason}", file=sys.stderr)
        sys.exit(1)
    print(f"{args.group_label}: {data['classification']}, {data['action_taken']}" + (f", PR #{pr_number}" if pr_number else ""))


if __name__ == "__main__":
    main()
