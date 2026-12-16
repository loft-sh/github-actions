"""One-shot backport approval from trusted workflow_run completion events."""

import json
import os
import re
import subprocess
import time
from datetime import datetime
from pathlib import Path
from urllib.parse import quote


# The QA review gate (qa-review-gate/src/gate.py) publishes `qa-review` through GitHub Actions
# and marks the pass it gives a head the bot made with this external id.
QA_REVIEW, BOT_PASS, GITHUB_ACTIONS_APP = "qa-review", "qa-review-gate:bot", 15368
# Issue events that record a pull request's base branch changing: by hand, or by
# GitHub when the old base branch was deleted.
RETARGET_EVENTS = frozenset({"base_ref_changed", "automatic_base_change_succeeded"})


class Skip(Exception):
    """An expected policy miss, reevaluated on the next completion event."""


class ApiFailure(Exception):
    """A sanitized gh failure, safe to include in an Actions annotation."""


def operation(path, payload):
    for fragment, name in (("/actions/runs/", "read workflow run"),
                           ("/actions/jobs/", "read workflow job"),
                           ("/rules/branches/", "read branch rules"),
                           ("/branches/", "read branch protection"),
                           ("/check-runs", "read check runs"),
                           ("/statuses", "read commit statuses"),
                           ("/events", "read pull request events"),
                           ("/reviews", "submit review" if payload is not None else "read reviews"),
                           ("/commits/", "find commit pull requests"),
                           ("/pulls", "read pull requests")):
        if fragment in path:
            return name
    return "read approver identity" if path == "user" else "GitHub API request"


class GitHub:
    def __init__(self, token):
        if not token:
            raise ValueError("missing GitHub token")
        self.env = {**os.environ, "GH_TOKEN": token}

    def api(self, path, payload=None, paginate=False):
        args = ["gh", "api", path]
        if paginate:
            args += ["--paginate", "--slurp"]
        if payload is not None:
            args += ["--input", "-"]
        try:
            result = subprocess.run(
                args, input=json.dumps(payload) if payload is not None else None,
                env=self.env, text=True, capture_output=True, timeout=120, check=True,
            )
        except subprocess.CalledProcessError as exc:
            status = re.search(r"\bHTTP ([45][0-9]{2})\b", exc.stderr or "")
            detail = f"HTTP {status.group(1)}" if status else f"exit code {exc.returncode}"
            raise ApiFailure(f"gh api: {operation(path, payload)}: {detail}") from None
        return json.loads(result.stdout)

    def items(self, path, key=None):
        pages = self.api(path, paginate=True)
        return [item for page in pages for item in (page[key] if key else page)]


def required_checks(api, repo, base, extra_checks=frozenset()):
    """Union classic branch protection with all enforced repository/org rules.

    Returns None for a branch with no required checks when the caller named extra
    checks: the gate then needs every check on the head green (all_green) on top of
    the extra checks, as the pull_request poll did. Without extra checks such a
    branch is refused, because nothing would gate the approval."""
    branch = quote(base, safe="")
    # Get a branch needs contents: read and exposes classic check app bindings.
    # The Actions token cannot read the same policy through GraphQL.
    protection = api.api(f"repos/{repo}/branches/{branch}")["protection"]
    checks = set()
    classic = protection.get("required_status_checks")
    if protection["enabled"] and classic is not None and classic.get("enforcement_level") != "off":
        checks.update((check["context"], check["app_id"]) for check in classic["checks"])
        if set(classic["contexts"]) != {name for name, _ in checks}:
            raise Skip("classic check policy is incomplete; verify branch protection and rerun")
    rules = api.items(f"repos/{repo}/rules/branches/{branch}?per_page=100")
    for rule in rules:
        if rule["type"] == "workflows":
            raise Skip("required workflows need a separate verified gate")
        if rule["type"] == "required_status_checks":
            checks.update((c["context"], c.get("integration_id"))
                          for c in rule["parameters"]["required_status_checks"])
    if not checks:
        if extra_checks:
            return None
        raise Skip("no required checks configured; refusing an empty gate")
    return checks


def rank(check):
    # Same information ordering as wait-for-ci.sh. A skipped/cancelled run
    # must not hide a failure, and a pending rerun must not reuse old success.
    weight = (3 if check["status"] != "completed" else
              1 if check["conclusion"] in ("skipped", "cancelled") else 2)
    return weight, check.get("started_at") or "", check["id"]


def check_signals(api, repo, sha):
    runs = api.items(f"repos/{repo}/commits/{sha}/check-runs?filter=all&per_page=100", "check_runs")
    statuses = api.items(f"repos/{repo}/commits/{sha}/statuses?per_page=100")
    return runs, statuses


def green(requirements, runs, statuses):
    for name, app_id in requirements:
        matching = [c for c in runs if c["name"] == name
                    and (app_id in (None, -1) or c["app"]["id"] == app_id)]
        legacy = [s for s in statuses if s["context"] == name]
        if not matching and not legacy:
            raise Skip(f"required check {name!r} has not registered")
        if matching:
            check = max(matching, key=rank)
            if (check["status"] != "completed"
                    or check["conclusion"] not in ("success", "neutral", "skipped")):
                raise Skip(f"required check {name!r} is pending or unsuccessful")
        # A status cannot satisfy an app-bound check; if both APIs publish the
        # same required name, both must pass, as GitHub branch protection does.
        if legacy:
            if app_id not in (None, -1) and not matching:
                raise Skip(f"required check {name!r} is missing its configured app")
            if max(legacy, key=lambda s: s["id"])["state"] != "success":
                raise Skip(f"required status {name!r} is pending or unsuccessful")


def all_green(runs, statuses, extra_checks):
    """Gate for a base branch with no required checks, used only with extra checks.

    Every check run and commit status on the commit must end green, like the
    pull_request poll (wait-for-ci.sh) that approved backports on such branches
    before. Each name and app pair is ranked on its own, so a skipped or cancelled
    rerun cannot hide a failure and a pending rerun cannot reuse an old success.
    GitHub Actions runs of the extra checks are left to passed(), which counts only
    pull_request jobs, so a failed /test-e2e dispatch does not block here."""
    latest = {}
    for check in runs:
        if check["name"] in extra_checks and check["app"]["id"] == GITHUB_ACTIONS_APP:
            continue
        key = (check["name"], check["app"]["id"])
        if key not in latest or rank(check) > rank(latest[key]):
            latest[key] = check
    for (name, _), check in sorted(latest.items(), key=lambda item: (item[0][0], item[0][1] or 0)):
        if (check["status"] != "completed"
                or check["conclusion"] not in ("success", "neutral", "skipped")):
            raise Skip(f"check {name!r} is pending or unsuccessful on a branch without required checks")
    contexts = {}
    for status in statuses:
        if status["context"] not in contexts or status["id"] > contexts[status["context"]]["id"]:
            contexts[status["context"]] = status
    for context, status in sorted(contexts.items()):
        if status["state"] != "success":
            raise Skip(f"status {context!r} is pending or unsuccessful on a branch without required checks")


def timestamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def last_retarget(api, repo, number):
    """When the PR's base branch last changed, or None if it never did.

    A retarget keeps the head SHA, so check runs on the head stay in place, but a
    pull_request run that started before it tested the head against the old base.
    base_ref_changed is listed by the issue events API, not the timeline API."""
    events = api.items(f"repos/{repo}/issues/{number}/events?per_page=100")
    return max((timestamp(e["created_at"]) for e in events if e.get("event") in RETARGET_EVENTS),
               default=None)


def pull_request_run(api, repo, sha, check, runs_by_id):
    """The pull_request workflow run on this head whose job published this Actions check run, or None.

    The run and job are read from the job URL GitHub Actions puts in details_url.
    A check run without that URL, or from another repository, does not count.
    details_url is set by whoever publishes the check, and custom checks posted
    with GITHUB_TOKEN (the QA review gate's, say) carry the same Actions app id,
    so the job record must name this check run as its own before its run counts."""
    match = re.fullmatch(rf"https://github\.com/{re.escape(repo)}/actions/runs/([0-9]+)/job/([0-9]+)",
                         check.get("details_url") or "", re.IGNORECASE)
    if not match:
        return None
    run_id, job_id = match.groups()
    job = api.api(f"repos/{repo}/actions/jobs/{job_id}")
    own = re.fullmatch(rf"https://api\.github\.com/repos/{re.escape(repo)}/check-runs/([0-9]+)",
                       job.get("check_run_url") or "", re.IGNORECASE)
    if (not own or int(own.group(1)) != check["id"]
            or str(job.get("run_id")) != run_id or job.get("head_sha") != sha):
        return None
    if run_id not in runs_by_id:
        runs_by_id[run_id] = api.api(f"repos/{repo}/actions/runs/{run_id}")
    run = runs_by_id[run_id]
    return run if run.get("event") == "pull_request" and run.get("head_sha") == sha else None


def passed(api, repo, sha, names, runs, retargeted_at=None):
    """Caller-named GitHub Actions checks that must have run and passed on the head.

    Stricter than a required check: skipped does not count, because a job skipped
    after a failed dependency never ran its tests. A commit status or another
    app's check run with the same name cannot satisfy it. Only jobs of a
    pull_request workflow run count: a workflow_dispatch of the same workflow on
    the same head (a filtered /test-e2e command run, say) publishes a check with
    the same name, may run a narrower suite, and may pass with failed tests.

    After a retarget (retargeted_at), only pull_request runs created after the base
    last changed count. Earlier ones tested the old base, and a suite dispatched for
    the new base (vcluster-pro's e2e-retarget.yaml) is a workflow_dispatch run, so a
    retargeted PR is left for a person until a pull_request run tests the new base."""
    runs_by_id = {}
    for name in sorted(names):
        matching = [c for c in runs if c["name"] == name and c["app"]["id"] == GITHUB_ACTIONS_APP]
        if not matching:
            raise Skip(f"extra required check {name!r} has not run on this head")
        jobs = [(c, run) for c in matching
                if (run := pull_request_run(api, repo, sha, c, runs_by_id)) is not None]
        if not jobs:
            raise Skip(f"extra required check {name!r} has not run from a pull_request workflow on this head")
        if retargeted_at is not None:
            # A rerun attempt keeps its run's created_at and event payload, so it
            # retests the old base and stays excluded too.
            jobs = [(c, run) for c, run in jobs if timestamp(run["created_at"]) > retargeted_at]
            if not jobs:
                raise Skip(f"extra required check {name!r} has no pull_request run since the base branch "
                           "changed; a person approves a retargeted backport")
        check = max((c for c, _ in jobs), key=rank)
        if check["status"] != "completed" or check["conclusion"] != "success":
            raise Skip(f"extra required check {name!r} is pending or has not passed")


def eligible(pr, repo, sha, authors, skip_labels):
    return (
        pr["state"] == "open" and not pr["draft"]
        and pr["head"]["repo"] is not None
        and pr["head"]["repo"]["full_name"] == repo
        and pr["base"]["repo"]["full_name"] == repo
        and pr["head"]["sha"] == sha
        and pr["head"]["ref"].startswith("backport/")
        and pr["user"]["login"] in authors
        and not any(label["name"].lower() in skip_labels for label in pr["labels"])
    )


def bot_pass(runs):
    """Leave the head for a person unless the QA review gate gave it the bot pass.
    The gate gives that pass only to a head the bot itself made, or to a rebase that left
    the diff unchanged; a head a person added to
    the backport gets a scope pass, a verdict or an override instead. A repo without the
    gate has no such run, and nothing changes there."""
    own = [c for c in runs if c["name"] == QA_REVIEW and c["app"]["id"] == GITHUB_ACTIONS_APP]
    if own and (max(own, key=lambda c: c["id"]).get("external_id") or "").partition("^")[0] != BOT_PASS:
        raise Skip("the QA review gate did not give this head the bot pass; a person approves it")


def commit_gate(requirements, runs, statuses, extra_checks):
    if requirements is None:
        all_green(runs, statuses, extra_checks)
    else:
        green(requirements, runs, statuses)


def gate(api, repo, pr, extra_checks=frozenset()):
    if pr["mergeable"] is not True:
        raise Skip("mergeability is unknown or conflicted; rerun after resolving")
    requirements = required_checks(api, repo, pr["base"]["ref"], extra_checks)
    runs, statuses = check_signals(api, repo, pr["head"]["sha"])
    commit_gate(requirements, runs, statuses, extra_checks)
    # Extra checks gate the tested head only: pull_request workflows report there,
    # and the test-merge commit below may carry no run of them at all. They must
    # also have tested the current base, so a retarget is read first.
    if extra_checks:
        passed(api, repo, pr["head"]["sha"], extra_checks, runs,
               last_retarget(api, repo, pr["number"]))
    bot_pass(runs)
    # GitHub prefers test-merge results when they exist. Never fall back to a
    # green head if the current test merge has published non-green checks.
    merge_sha = pr.get("merge_commit_sha")
    if merge_sha and merge_sha != pr["head"]["sha"]:
        runs, statuses = check_signals(api, repo, merge_sha)
        if runs or statuses:
            commit_gate(requirements, runs, statuses, extra_checks)


def wait_for_mergeability(reader, path, pr, repo, sha, authors, skip_labels):
    original_base = pr["base"]
    for attempt in range(10):
        if not eligible(pr, repo, sha, authors, skip_labels) or (
                pr["base"]["ref"] != original_base["ref"]
                or pr["base"]["sha"] != original_base["sha"]):
            raise Skip("PR eligibility, head or base changed during evaluation")
        if pr["mergeable"] is not None:
            return pr
        if attempt < 9:
            time.sleep(3)
            pr = reader.api(path)
    return pr


def evaluate(reader, approver, repo, event, authors, skip_labels, extra_checks=frozenset()):
    run = event["workflow_run"]
    if (event["action"] != "completed" or run["status"] != "completed"
            or run["event"] != "pull_request"
            or run["head_repository"]["full_name"] != repo
            or not run["head_branch"].startswith("backport/")):
        return
    sha = run["head_sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("invalid completion SHA")
    # Do not trust workflow_run.pull_requests, which can be empty on reruns.
    # Resolve the exact completed commit, then read current PR policy from API.
    candidates = reader.items(f"repos/{repo}/commits/{sha}/pulls?per_page=100")
    evaluate_candidates(reader, approver, repo, candidates, authors, skip_labels, sha, extra_checks)


def reconcile(reader, approver, repo, authors, skip_labels, extra_checks=frozenset()):
    candidates = reader.items(f"repos/{repo}/pulls?state=open&per_page=100")
    evaluate_candidates(reader, approver, repo, candidates, authors, skip_labels,
                        extra_checks=extra_checks)


def evaluate_candidates(reader, approver, repo, candidates, authors, skip_labels, sha=None,
                        extra_checks=frozenset()):
    failures = 0
    for candidate in candidates:
        try:
            evaluate_candidate(reader, approver, repo, candidate, authors, skip_labels, sha,
                               extra_checks)
        except Exception as exc:
            if sha is not None:
                raise
            # A broken candidate must not starve other PRs. Avoid printing API data.
            failures += 1
            detail = str(exc) if isinstance(exc, ApiFailure) else type(exc).__name__
            print(f"::warning::Reconcile candidate failed ({detail}); retry on next schedule.")
    if failures:
        raise RuntimeError(f"{failures} reconciliation candidate(s) failed")


def evaluate_candidate(reader, approver, repo, candidate, authors, skip_labels, sha,
                       extra_checks=frozenset()):
    number = candidate["number"]
    if type(number) is not int or number <= 0:
        raise ValueError("invalid PR number")
    path = f"repos/{repo}/pulls/{number}"
    pr = reader.api(path)
    sha = sha or pr["head"]["sha"]
    if not re.fullmatch(r"[0-9a-f]{40}", sha):
        raise ValueError("invalid PR SHA")
    if not eligible(pr, repo, sha, authors, skip_labels):
        print(f"PR #{number}: skip: not eligible")
        return
    try:
        pr = wait_for_mergeability(reader, path, pr, repo, sha, authors, skip_labels)
        gate(reader, repo, pr, extra_checks)
        login = approver.api("user")["login"]
        if login == pr["user"]["login"]:
            raise Skip("approver is the PR author")
        reviews = approver.items(f"{path}/reviews?per_page=100")
        own = [r for r in reviews if r["user"]["login"] == login
               and r["state"] != "COMMENTED" and r["state"] != "PENDING"]
        if own:
            latest = max(own, key=lambda r: r["id"])
            if latest["state"] == "APPROVED" and latest["commit_id"] == sha:
                print(f"PR #{number}: already approved at {sha}")
                return
        current = reader.api(path)
        current = wait_for_mergeability(reader, path, current, repo, sha, authors, skip_labels)
        if (not eligible(current, repo, sha, authors, skip_labels)
                or current["base"]["ref"] != pr["base"]["ref"]
                or current["base"]["sha"] != pr["base"]["sha"]):
            raise Skip("PR eligibility, head or base changed during evaluation")
        gate(reader, repo, current, extra_checks)
        # commit_id prevents a racing push receiving approval for its new SHA.
        review = approver.api(f"{path}/reviews", {
            "commit_id": sha, "event": "APPROVE",
            "body": ("Approved by the shared backport workflow after all required checks passed."
                     if not extra_checks else
                     "Approved by the shared backport workflow after all required checks "
                     "(every check when the base branch requires none) and "
                     + ", ".join(sorted(extra_checks)) + " passed."),
        })
        if review["state"] != "APPROVED" or review["commit_id"] != sha:
            raise ValueError("could not verify approval")
        print(f"PR #{number}: approved tested commit {sha}")
    except Skip as exc:
        print(f"PR #{number}: skip: {exc}")


def extra_required_checks(value):
    """Comma-separated check names; surrounding whitespace and empty entries are ignored."""
    return frozenset(name.strip() for name in value.split(",") if name.strip())


def main():
    try:
        event_name = os.environ["GITHUB_EVENT_NAME"]
        if event_name not in ("workflow_run", "schedule"):
            raise ValueError("expected workflow_run or schedule")
        repo = os.environ["GITHUB_REPOSITORY"]
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("invalid repository")
        reader, approver = GitHub(os.environ["CI_READ_TOKEN"]), GitHub(os.environ["APPROVER_TOKEN"])
        authors = set(os.environ["TRUSTED_AUTHORS"].split(","))
        labels = {s.strip().lower() for s in os.environ.get("SKIP_LABELS", "").split(",") if s.strip()}
        extra = extra_required_checks(os.environ.get("EXTRA_REQUIRED_CHECKS", ""))
        if event_name == "schedule":
            reconcile(reader, approver, repo, authors, labels, extra)
        else:
            event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
            evaluate(reader, approver, repo, event, authors, labels, extra)
    except Exception as exc:
        # Never print an API body, token, or attacker-controlled workflow command.
        detail = str(exc) if isinstance(exc, ApiFailure) else type(exc).__name__
        print(f"::warning::Completion approval failed ({detail}); "
              "inspect required checks and token permissions, then rerun this workflow.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
