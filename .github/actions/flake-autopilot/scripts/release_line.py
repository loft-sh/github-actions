#!/usr/bin/env python3
"""What a release line has of a fix made on main, for a nightly run a person handed in from a release branch or one
of its tags: in the commit the run tested, on the branch only after it, in an open backport, or not backported."""

import os
import re
import subprocess
import sys

from collect_nightly import gh_api

READ_ERRORS = (subprocess.CalledProcessError, ValueError, KeyError, TypeError, AttributeError)


def is_ancestor(repo, older, newer, api=gh_api):
    """True when commit `older` is `newer` or one of its ancestors."""
    return api(f"repos/{repo}/compare/{older}...{newer}").get("status") in ("ahead", "identical")


BY_HAND = re.compile(r"^(?:bp|backport)", re.I)


def release_part():
    """The release branch naming as it appears inside a branch name: `release-5.0` on loft-enterprise, `v0.38` on vcluster-pro."""
    form = os.environ.get("FLAKE_AUTOPILOT_RELEASE_BRANCH_FORMAT") or "release-X.Y"
    return re.compile(re.escape(form).replace("X", r"\d+").replace("Y", r"\d+"))


def backports_of(prs, number):
    """The release branch's pull requests that carry main's pull request `number`: `pr-<number>` in the branch name,
    as the backport bot writes it, or `(#<number>)` in the title; or one made by hand, a title that says backport and
    names `#<number>` (ex: "backport #9382 and #9338") or a `bp`/`backport` branch with the number in it (`bp50-9382-9338`). A
    branch with a `release-x.y` part is the bot's, and its numbers are the release's or a ticket's."""
    named = re.compile(rf"(?<![0-9A-Za-z])pr-{number}(?![0-9])")
    hand_title, hand_branch = re.compile(rf"\bback-?port.*#{number}(?![0-9])", re.I), re.compile(rf"(?<![0-9A-Za-z]){number}(?![0-9A-Za-z])")
    return [p for p in prs if named.search(p["branch"]) or f"(#{number})" in p["title"] or hand_title.search(p["title"])
            or (BY_HAND.match(p["branch"]) and not release_part().search(p["branch"]) and hand_branch.search(p["branch"]))]


class ReleaseLine:
    """One release run: its tag or branch, its release branch, the commit it tested, and the branch's pull requests, read once."""

    def __init__(self, repo, release, head_sha, api=gh_api):
        self.repo, self.ref, self.branch, self.head_sha, self.api = repo, release.get("ref") or release["branch"], release["branch"], head_sha, api
        self._prs = None

    def prs(self):
        if self._prs is None:
            found, page = [], 1
            while True:
                batch = self.api(f"repos/{self.repo}/pulls?state=all&base={self.branch}&per_page=100&page={page}")
                found += [{"number": p["number"], "url": p.get("html_url") or "", "title": p.get("title") or "",
                           "branch": (p.get("head") or {}).get("ref") or "", "open": p.get("state") == "open",
                           "merged": bool(p.get("merged_at")), "merge_sha": p.get("merge_commit_sha") or ""} for p in batch]
                if len(batch) < 100:
                    break
                page += 1
            self._prs = found
        return self._prs

    def tested(self, sha):
        return bool(sha) and is_ancestor(self.repo, sha, self.head_sha, self.api)

    def fix_state(self, ref):
        """Where the fix `ref`, ("pr", number) or ("commit", sha), stands for this run. `state` is `in-run` (the tested
        commit has it), `after-run` (the release branch got it later), `backport-open`, `needs-backport`, `not-merged`
        (the fix itself is not merged) or `unknown`; `pr` and `backport` are the pull requests behind it."""
        kind, value = ref
        try:
            if kind == "commit":
                if self.tested(value):
                    return {"state": "in-run"}
                pr = next((p for p in self.api(f"repos/{self.repo}/commits/{value}/pulls")
                           if (p.get("merge_commit_sha") or "").startswith(value.lower())), None)
                if not pr:
                    return {"state": "after-run" if is_ancestor(self.repo, value, self.branch, self.api) else "needs-backport"}
            else:
                pr = self.api(f"repos/{self.repo}/pulls/{value}")
            out = {"pr": pr["number"], "url": pr.get("html_url") or ""}
            if not pr.get("merged_at"):
                return {**out, "state": "not-merged" if pr.get("state") == "open" else "unknown"}
            if self.tested(pr.get("merge_commit_sha")):
                return {**out, "state": "in-run"}
            if (pr.get("base") or {}).get("ref") == self.branch:
                return {**out, "state": "after-run"}
            found = backports_of(self.prs(), pr["number"])
            merged = [p for p in found if p["merged"]]
            for p in merged:
                if self.tested(p["merge_sha"]):
                    return {**out, "state": "in-run", "backport": p["number"], "backport_url": p["url"]}
            for state, group in (("after-run", merged), ("backport-open", [p for p in found if p["open"]])):
                if group:
                    return {**out, "state": state, "backport": group[0]["number"], "backport_url": group[0]["url"]}
            on_branch = bool(pr.get("merge_commit_sha")) and is_ancestor(self.repo, pr["merge_commit_sha"], self.branch, self.api)
            return {**out, "state": "after-run" if on_branch else "needs-backport"}
        except READ_ERRORS as e:
            print(f"::warning::could not read what {self.branch} has of {value}: {e}", file=sys.stderr)
            return {"state": "unknown"}
