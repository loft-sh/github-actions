#!/usr/bin/env python3
"""backport-carry-deletions: delete, on a backport branch, the files the source
change deletes but the cherry-pick kept.

The backport bot runs with commitConflicts: when a cherry-pick conflicts it
stages everything with `git add --all` and commits. In a modify/delete conflict
(the source deletes a file the release branch has changed) git leaves the
release branch's copy in the tree, with no conflict markers, so the commit
keeps the file and a marker scan finds nothing (DEVOPS-2324). The commit
message still names the file under "# Conflicts:", below
"(cherry picked from commit <sha>)".

For every commit the backport branch adds over its target, this script reads
those two lines. A conflicted path is a lost deletion when:

  - the source commit deleted it (its first parent has it, it does not),
  - the branch's last source commit does not have it either, so a later commit
    of the same change did not bring it back,
  - the branch tip still has it, and no commit after the conflicted one
    touched it.

It deletes those paths in one commit, pushes it to the branch and says so on
the backport PR. Before the push it labels the PR backport-needs-review:
auto-approve-bot-prs never approves a PR with that label, so a person checks
the change before it merges. The working tree and the checked-out branch are never touched:
the commit is built on a temporary index.

A conflicted path the release branch did not have before the backport, but the
branch tip has, came back from the source side of a delete/modify conflict: the
release branch had deleted it. Which side is right needs a person, so that path
is only reported, with a warning and on the PR, and the PR gets the same
label.

Advisory: every path, including an unexpected exception, ends with exit 0 and a
conclusion of carried, unchanged, skipped or failed. A second run finds nothing
to do.

Env:
  TARGET_BRANCHES    JSON array of release branches, e.g. ["release-4.11"]; the
                     branch of each is backport/<target>/pr-<PR_NUMBER>
  PR_NUMBER          source pull request number
  TARGET_BRANCH      one release branch, instead of TARGET_BRANCHES
  BACKPORT_BRANCH    its backport branch, instead of PR_NUMBER
  REMOTE             git remote to fetch from and push to (default origin)
  PUSH               "false" builds the commit without pushing or commenting
  GH_TOKEN           token for fetch, push and the PR comment; never logged
  GITHUB_REPOSITORY  owner/repo of the backport PRs
  GITHUB_API_URL     GitHub API base (default https://api.github.com)
  GITHUB_OUTPUT      standard Actions output file
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

BOT_NAME = "github-actions[bot]"
BOT_EMAIL = "41898282+github-actions[bot]@users.noreply.github.com"
MARKER = "<!-- backport-carry-deletions -->"
# auto-approve-bot-prs never approves a PR with this label, so a person reads
# the change this script made or the file it reports.
HOLD_LABEL = "backport-needs-review"

PICKED_FROM = re.compile(r"^\(cherry picked from commit ([0-9a-f]{40})\)$", re.M)

# Where the backport bot cuts the joined refs in its branch name.
MAX_REF_VALUES_LEN = 200
# The bot's single-commit name. Only this form has a multi-commit variant.
BOT_BRANCH = re.compile(r"backport/.+/pr-[0-9]+")


class Skip(Exception):
    """An expected condition: nothing to carry on this branch."""


def emit(key: str, value: str) -> None:
    with open(os.environ.get("GITHUB_OUTPUT", os.devnull), "a", encoding="utf-8") as f:
        f.write(f"{key}={value}\n")


def git(*args: str, check: bool = True, env: dict[str, str] | None = None) -> str:
    full = os.environ.copy()
    token = os.environ.get("GH_TOKEN", "")
    if token:
        # The token goes in through the environment, never argv or .git/config.
        auth = base64.b64encode(f"x-access-token:{token}".encode()).decode()
        full.update(GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="http.extraheader",
                    GIT_CONFIG_VALUE_0=f"AUTHORIZATION: basic {auth}")
    full.update(env or {})
    res = subprocess.run(["git", *args], capture_output=True, text=True, env=full)
    if check and res.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {res.stderr.strip()}")
    return res.stdout


def has(rev: str, path: str) -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{rev}:{path}"],
                          capture_output=True).returncode == 0


def api(method: str, path: str, body: dict | None = None):
    base = os.environ.get("GITHUB_API_URL") or "https://api.github.com"
    req = urllib.request.Request(
        f"{base}{path}", method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {os.environ['GH_TOKEN']}",
                 "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=30) as res:
        return json.load(res)


def is_backport_branch(candidate: str, branch: str) -> bool:
    """Whether candidate is the bot's branch for branch (backport/<target>/pr-<n>): the bot
    repeats pr-<n> once per backported commit, joined by "_" and cut at 200 characters.
    The same rule as is_backport_branch in backport-fix-imports and isBackportHeadBranch
    in link-backport-prs."""
    if candidate == branch:
        return True
    if not BOT_BRANCH.fullmatch(branch):
        return False
    prefix, _, ref = branch.rpartition("/")
    values = candidate.removeprefix(prefix + "/")
    if values == candidate or not len(ref) <= len(values) <= MAX_REF_VALUES_LEN:
        return False
    repeated = (ref + "_") * (MAX_REF_VALUES_LEN // len(ref) + 1)
    if len(values) == MAX_REF_VALUES_LEN:
        return values == repeated[:MAX_REF_VALUES_LEN]
    return values + "_" == repeated[:len(values) + 1]


def resolve_branch(remote: str, branch: str) -> str:
    """The backport PR's real head: branch itself or, for the bot's name, its
    multi-commit form. Two matches are a skip, not a guess."""
    patterns = [f"refs/heads/{branch}"] + ([f"refs/heads/{branch}_*"] if BOT_BRANCH.fullmatch(branch) else [])
    heads = git("ls-remote", "--heads", remote, *patterns).split()
    found = sorted(h.removeprefix("refs/heads/") for h in heads[1::2])
    found = [h for h in found if is_backport_branch(h, branch)]
    if len(found) > 1:
        raise Skip(f"several backport branches match {branch}: {', '.join(found)}; check them by hand")
    if not found:
        # A label with no cherry-pick branch (a legacy line, a failed pick) has nothing to carry.
        raise Skip(f"no {branch} branch on {remote}; nothing to carry")
    return found[0]


def parse(message: str) -> tuple[str | None, list[str]]:
    """The source commit and the conflicted paths a cherry-pick commit message records."""
    picked = PICKED_FROM.findall(message)
    paths: list[str] = []
    lines = message.splitlines()
    if "# Conflicts:" in lines:
        for line in lines[lines.index("# Conflicts:") + 1:]:
            if not line.startswith("#\t"):
                break
            paths.append(line[2:])
    return (picked[-1] if picked else None), paths


def has_commit(sha: str) -> bool:
    return subprocess.run(["git", "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True).returncode == 0


def ensure_commit(remote: str, sha: str) -> bool:
    """Whether sha is here, fetching it by id when it is not (a source PR merged into a
    branch the checkout did not fetch)."""
    if has_commit(sha):
        return True
    git("fetch", "-q", "--no-tags", remote, sha, check=False)
    return has_commit(sha)


def classify(remote: str, target_ref: str, tip: str) -> tuple[list[str], list[str]]:
    """Paths to delete, and paths to report, for the branch whose tip is tip."""
    commits = git("rev-list", "--reverse", f"{target_ref}..{tip}").split()
    if not commits:
        return [], []
    base = git("merge-base", target_ref, tip).strip()
    picks = []
    for commit in commits:
        source, paths = parse(git("log", "-1", "--format=%B", commit))
        if source:
            picks.append((commit, source, paths))
    if not picks:
        return [], []
    last_source = picks[-1][1]
    if not ensure_commit(remote, last_source):
        raise RuntimeError(f"source commit {last_source[:12]} is not reachable from {remote}")

    delete: list[str] = []
    report: list[str] = []
    for commit, source, paths in picks:
        if not paths:
            continue
        if not ensure_commit(remote, source):
            print(f"::warning::source commit {source[:12]} is not reachable from {remote}; "
                  f"check {', '.join(paths)} by hand")
            continue
        for path in paths:
            if path in delete or path in report or not has(tip, path):
                continue
            if git("log", "-1", "--format=%H", f"{commit}..{tip}", "--", path).strip():
                # Someone changed it after the pick; theirs is the answer.
                continue
            if has(f"{source}^1", path) and not has(source, path) and not has(last_source, path):
                delete.append(path)
            elif not has(base, path):
                report.append(path)
    return delete, report


def commit_deletions(tip: str, paths: list[str], target: str) -> str:
    """A commit on tip that deletes paths, built on a temporary index."""
    with tempfile.TemporaryDirectory() as tmp:
        env = {"GIT_INDEX_FILE": os.path.join(tmp, "index")}
        git("read-tree", tip, env=env)
        git("rm", "-q", "--cached", "--", *paths, env=env)
        tree = git("write-tree", env=env).strip()
    listed = "\n".join(f"- {p}" for p in paths)
    body = (f"The cherry-pick onto {target} conflicted on files the source change deletes, "
            f"because {target} had changed them. git kept the {target} copy and the backport "
            f"committed it. Delete them as the source change does:\n\n{listed}")
    ident = {"GIT_AUTHOR_NAME": BOT_NAME, "GIT_AUTHOR_EMAIL": BOT_EMAIL,
             "GIT_COMMITTER_NAME": BOT_NAME, "GIT_COMMITTER_EMAIL": BOT_EMAIL}
    return git("commit-tree", tree, "-p", tip,
               "-m", "fix(backport): delete the files the source change deletes",
               "-m", body, env=ident).strip()


def comment_body(target: str, commit: str, deleted: list[str], review: list[str],
                 held: bool = False) -> str:
    parts = [MARKER]
    if deleted:
        listed = "\n".join(f"- `{p}`" for p in deleted)
        parts.append(
            "### Deletions carried from the source change\n\n"
            f"The cherry-pick conflicted on files the source change deletes, because `{target}` "
            "had changed them. git kept this branch's copy, without conflict markers, and the "
            f"backport committed it. {commit} deletes them, as the source change does:\n\n{listed}\n\n"
            f"If `{target}` still needs one of them, revert {commit} and resolve it by hand.")
    if review:
        listed = "\n".join(f"- `{p}`" for p in review)
        parts.append(
            f"### Files `{target}` had deleted\n\n"
            f"The cherry-pick conflicted on files `{target}` had deleted and the source change "
            "modifies. The backport brings back the source's copy, without conflict markers. "
            f"Check whether `{target}` needs them; if not, delete them in this PR.\n\n{listed}")
    if held:
        parts.append(f"Auto-approve is off: the `{HOLD_LABEL}` label keeps this PR for a person.")
    return "\n\n".join(parts)


def open_pr(branch: str) -> int | None:
    repo = os.environ["GITHUB_REPOSITORY"]
    head = urllib.parse.quote(f"{repo.split('/')[0]}:{branch}")
    prs = api("GET", f"/repos/{repo}/pulls?state=open&head={head}")
    return prs[0]["number"] if prs else None


def hold(number: int) -> None:
    """Label the PR so auto-approve leaves it for a person. Adding a label it has is a no-op."""
    api("POST", f"/repos/{os.environ['GITHUB_REPOSITORY']}/issues/{number}/labels",
        {"labels": [HOLD_LABEL]})


def comment(number: int, body: str, made_commit: bool) -> None:
    """Post on the backport PR, or update the earlier note when this run made a commit.

    The marker finds the earlier note. An Actions or GitHub App token cannot read
    GET /user, so a lookup of the token's login would stop the comment for them."""
    repo = os.environ["GITHUB_REPOSITORY"]
    notes = [c for c in api("GET", f"/repos/{repo}/issues/{number}/comments?per_page=100")
             if (c.get("body") or "").startswith(MARKER)]
    if not notes:
        api("POST", f"/repos/{repo}/issues/{number}/comments", {"body": body})
    elif made_commit:
        api("PATCH", f"/repos/{repo}/issues/comments/{notes[-1]['id']}", {"body": body})


def carry(target: str, branch: str, remote: str, push: bool) -> dict:
    branch = resolve_branch(remote, branch)
    git("fetch", "-q", "--no-tags", remote,
        *(f"+refs/heads/{b}:refs/remotes/{remote}/{b}" for b in (target, branch)))
    tip = git("rev-parse", f"{remote}/{branch}").strip()
    delete, review = classify(remote, f"{remote}/{target}", tip)
    for path in review:
        print(f"::warning::{branch}: {path} was deleted on {target}; the conflicted pick brings "
              "back the source's copy. Check whether it belongs there")
    result = {"target": target, "branch": branch, "deleted": delete, "review": review, "commit": "",
              "held": False}
    if not delete:
        result.update(conclusion="unchanged", reason=f"{branch}: no deletion to carry"
                      + (f", {len(review)} file(s) to review" if review else ""))
    else:
        commit = commit_deletions(tip, delete, target)
        result.update(commit=commit, conclusion="carried",
                      reason=f"{branch}: deleted {len(delete)} file(s) the source change deletes")
        print(f"::notice::{branch}: deleting {', '.join(delete)}, which the source change deletes")
    if not push or not (delete or review):
        return result
    # Label before the push, so auto-approve never sees the new head without it.
    # The deletion is what the source change does, so a failed label does not
    # stop the push; it only warns.
    number = None
    try:
        number = open_pr(branch)
        if number is None:
            print(f"::warning::no open PR for {branch}, so it was not held for review and the note was not posted")
        else:
            hold(number)
            result["held"] = True
    except Exception as e:  # noqa: BLE001 -- the hold is a safeguard; the carry goes on
        print(f"::warning::{branch}: could not label the backport PR {HOLD_LABEL}, so auto-approve "
              f"may approve it; review it by hand: {e}")
    if delete:
        git("push", "-q", remote, f"{result['commit']}:refs/heads/{branch}")
    if number is not None:
        try:
            comment(number, comment_body(target, result["commit"][:12], delete, review, result["held"]),
                    bool(delete))
        except Exception as e:  # noqa: BLE001 -- the commit is pushed; the note is extra
            print(f"::warning::{branch}: could not comment on the backport PR: {e}")
    return result


def targets() -> list[tuple[str, str]]:
    if os.environ.get("TARGET_BRANCH"):
        target = os.environ["TARGET_BRANCH"]
        branch = os.environ.get("BACKPORT_BRANCH") or f"backport/{target}/pr-{os.environ.get('PR_NUMBER', '')}"
        return [(target, branch)]
    names = json.loads(os.environ.get("TARGET_BRANCHES") or "[]")
    number = os.environ.get("PR_NUMBER", "")
    if names and not number.isdigit():
        raise Skip("pr-number is required with target-branches")
    return [(t, f"backport/{t}/pr-{number}") for t in names]


def main() -> int:
    remote = os.environ.get("REMOTE") or "origin"
    push = os.environ.get("PUSH", "true") != "false"
    results: list[dict] = []
    try:
        pairs = targets()
        if not pairs:
            raise Skip("no target branches; nothing to carry")
        for target, branch in pairs:
            try:
                results.append(carry(target, branch, remote, push))
            except Skip as e:
                print(f"::notice::{e}")
                results.append({"target": target, "branch": branch, "conclusion": "skipped", "reason": str(e)})
            except Exception as e:  # noqa: BLE001 -- advisory: never fail the backport
                reason = str(e).splitlines()[0] if str(e) else type(e).__name__
                print(f"::warning::backport-carry-deletions failed on {branch}: {reason}; "
                      "check the backport PR for files the source change deletes")
                results.append({"target": target, "branch": branch, "conclusion": "failed", "reason": reason})
        conclusions = {r["conclusion"] for r in results}
        conclusion = next(c for c in ("failed", "carried", "unchanged", "skipped") if c in conclusions)
        reason = "; ".join(r["reason"] for r in results)
    except Skip as e:
        conclusion, reason = "skipped", str(e)
        print(f"::notice::{e}")
    except Exception as e:  # noqa: BLE001 -- advisory: never fail the backport
        conclusion = "failed"
        reason = str(e).splitlines()[0] if str(e) else type(e).__name__
        print(f"::warning::backport-carry-deletions failed: {reason}")
    emit("conclusion", conclusion)
    emit("reason", reason.replace("\n", " "))
    emit("result", json.dumps(results))
    print(f"conclusion={conclusion} reason={reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
