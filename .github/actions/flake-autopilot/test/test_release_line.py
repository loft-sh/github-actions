import contextlib
import io
import os
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

from release_line import ReleaseLine, backports_of, is_ancestor  # noqa: E402

REPO = "loft-sh/loft-enterprise"
RELEASE = {"ref": "v5.0.0-rc.7", "branch": "release-5.0", "forked_at": "2026-11-03T20:55:01Z"}
HEAD = "ef7671127b"


def pr(number, base="main", merged="", merge_sha="", state="closed", branch="", title=""):
    return {"number": number, "html_url": f"https://github.com/{REPO}/pull/{number}", "title": title or f"fix #{number}", "state": state,
            "merged_at": merged or None, "merge_commit_sha": merge_sha, "base": {"ref": base}, "head": {"ref": branch or f"fix-{number}"}}


class FakeGitHub:
    """Answers the three reads a release line makes; `tested` are the commits the run's commit has."""

    def __init__(self, prs=(), tested=(), on_branch=(), commit_prs=None, release_prs=()):
        self.prs = {p["number"]: p for p in prs}
        self.tested, self.on_branch = set(tested), set(on_branch)
        self.commit_prs, self.release_prs, self.calls = commit_prs or {}, list(release_prs), []

    def __call__(self, path):
        self.calls.append(path)
        tail = path.removeprefix(f"repos/{REPO}/")
        if tail.startswith("compare/"):
            older, newer = tail.removeprefix("compare/").split("...")
            has = self.tested if newer == HEAD else self.on_branch
            return {"status": "ahead" if older in has else "diverged"}
        if tail.startswith("pulls?"):
            self.assert_release_list(tail)
            page = int(tail.rsplit("page=", 1)[1])
            return self.release_prs[(page - 1) * 100:page * 100]
        if tail.startswith("pulls/"):
            return self.prs[int(tail.removeprefix("pulls/"))]
        if tail.startswith("commits/"):
            return self.commit_prs.get(tail.split("/")[1], [])
        raise AssertionError(path)

    def assert_release_list(self, tail):
        assert "state=all&base=release-5.0&per_page=100" in tail, tail


def line(api):
    return ReleaseLine(REPO, RELEASE, HEAD, api)


class LineTest(unittest.TestCase):
    def test_the_line_knows_its_tag_and_its_branch(self):
        rel = line(FakeGitHub())
        self.assertEqual((rel.ref, rel.branch, rel.head_sha), ("v5.0.0-rc.7", "release-5.0", HEAD))
        self.assertEqual(ReleaseLine(REPO, {"branch": "release-5.0"}, HEAD).ref, "release-5.0", "a run on the branch itself")


class AncestorTest(unittest.TestCase):
    def test_a_commit_is_in_another_when_the_compare_says_ahead_or_identical(self):
        for status, want in (("ahead", True), ("identical", True), ("behind", False), ("diverged", False), (None, False)):
            self.assertEqual(is_ancestor(REPO, "a", "b", lambda path, status=status: {"status": status}), want, status)
        paths = []
        is_ancestor(REPO, "old", "new", lambda path: paths.append(path) or {})
        self.assertEqual(paths, [f"repos/{REPO}/compare/old...new"], "the older commit is the base")


class BackportsOfTest(unittest.TestCase):
    def prs(self, *pairs):
        return [{"number": i, "branch": branch, "title": title} for i, (branch, title) in enumerate(pairs)]

    def test_the_backport_bot_s_branch_names_and_a_hand_made_one_carry_the_number(self):
        prs = self.prs(("backport/release-5.0/pr-9767", "x"), ("backport-release-5.0-pr-9767", "x"),
                       ("backport/release-5.0/pr-9330_pr-9767_pr-9331", "x"), ("backport/release-5.0/pr-97670", "x"),
                       ("backport/release-5.0/pr-19767", "x"), ("renovate/release-5.0-gomod", "x"), ("spr-9767", "x"))
        self.assertEqual([p["number"] for p in backports_of(prs, 9767)], [0, 1, 2])

    def test_the_release_part_of_a_branch_name_follows_the_repository_format(self):
        """vcluster-pro names its lines vX.Y, so a hand-made `bp` branch with `v0.38` in it is the bot's naming, not a number."""
        from release_line import release_part
        with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_RELEASE_BRANCH_FORMAT": "vX.Y"}):
            self.assertIsNotNone(release_part().search("backport/v0.38/pr-9767"))
            self.assertIsNone(release_part().search("backport/release-5.0/pr-9767"))
            prs = self.prs(("bp-v0.38-9767", "x"), ("bp-9767", "x"))
            self.assertEqual([p["number"] for p in backports_of(prs, 9767)], [1], "the v0.38 part is the line, not a number the bot wrote")
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FLAKE_AUTOPILOT_RELEASE_BRANCH_FORMAT", None)
            self.assertIsNotNone(release_part().search("backport/release-5.0/pr-9767"))

    def test_the_title_carries_the_number_when_the_branch_does_not(self):
        prs = self.prs(("cherry-pick-audit", "[release-5.0] fix(audit): redact (#9767)"), ("cherry-pick-other", "fix (#97671)"),
                       ("cherry-pick-third", "fix #9767 by hand"))
        self.assertEqual([p["number"] for p in backports_of(prs, 9767)], [0])

    def test_a_backport_made_by_hand_names_the_number_in_its_title_or_branch(self):
        prs = self.prs(("bp50-9382-9338", "[release-5.0] test(e2e): backport #9382 and #9338"), ("fix-audit", "Backport of #9382"),
                       ("bp50-9338", "x"), ("backport-9382", "x"), ("fix-9382-audit", "x"), ("bp50-93820", "backport #93820"),
                       ("fix-audit", "follow-up to #9382"), ("bp9382", "x"), ("bp50-9382abc", "x"), ("BP50-9382", "x"), ("fix-audit", "Back-port of #9382"))
        self.assertEqual([p["number"] for p in backports_of(prs, 9382)], [0, 1, 3, 9, 10],
                         "#9543 was a hand-made backport of #9382 and the release report said it needs one")
        self.assertEqual([p["number"] for p in backports_of(prs, 9338)], [0, 2])
        self.assertEqual(backports_of(prs, 50), [], "the 50 of bp50 is the release, not a pull request")
        bot = self.prs(("backport/release-5.0/pr-9056", "x"), ("backport/release-4.10/engnode-601", "x"))
        self.assertEqual([backports_of(bot, n) for n in (5, 0, 4, 10, 601)], [[]] * 5, "the bot's release-x.y branch is no hand-made backport of PR #5, #0, #4, #10 or #601")
        self.assertEqual([p["number"] for p in backports_of(bot, 9056)], [0], "the bot's own pr-<n> still counts")

    def test_a_hand_made_open_backport_is_named(self):
        api = FakeGitHub([pr(9382, merged="2026-11-17", merge_sha="m9382")],
                         release_prs=[pr(9543, "release-5.0", state="open", branch="bp50-9382-9338", title="[release-5.0] test(e2e): backport #9382 and #9338")])
        self.assertEqual(line(api).fix_state(("pr", "9382")), {"pr": 9382, "url": f"https://github.com/{REPO}/pull/9382", "state": "backport-open",
                                                             "backport": 9543, "backport_url": f"https://github.com/{REPO}/pull/9543"})


class FixStateTest(unittest.TestCase):
    def test_a_fix_merged_before_the_branch_left_main_is_in_the_run(self):
        api = FakeGitHub([pr(9100, merged="2026-10-30", merge_sha="m9100")], tested={"m9100"})
        self.assertEqual(line(api).fix_state(("pr", "9100")), {"pr": 9100, "url": f"https://github.com/{REPO}/pull/9100", "state": "in-run"})
        self.assertFalse([c for c in api.calls if "pulls?" in c], "no backport lookup when the run's commit already has the fix")

    def test_a_fix_on_main_with_no_backport_needs_one(self):
        api = FakeGitHub([pr(9500, merged="2026-11-10", merge_sha="m9500")],
                         release_prs=[pr(9600, "release-5.0", "2026-11-12", "b9600", branch="backport/release-5.0/pr-9501")])
        self.assertEqual(line(api).fix_state(("pr", "9500"))["state"], "needs-backport")

    def test_a_merge_commit_that_reached_the_branch_without_a_backport_needs_none(self):
        fix = pr(9500, merged="2026-11-10", merge_sha="m9500")
        api = FakeGitHub([fix], on_branch={"m9500"})
        self.assertEqual(line(api).fix_state(("pr", "9500")), {"pr": 9500, "url": f"https://github.com/{REPO}/pull/9500", "state": "after-run"},
                         "main merged into the release branch after the tag: the next tag has the fix, no `pr-9500` backport exists or is needed")
        self.assertIn(f"repos/{REPO}/compare/m9500...release-5.0", api.calls)
        self.assertEqual(line(FakeGitHub([pr(9500, merged="2026-11-10")])).fix_state(("pr", "9500"))["state"], "needs-backport", "no merge commit to look for")

    def test_an_open_backport_is_named(self):
        api = FakeGitHub([pr(9500, merged="2026-11-10", merge_sha="m9500")],
                         release_prs=[pr(9600, "release-5.0", state="open", branch="backport/release-5.0/pr-9500")])
        self.assertEqual(line(api).fix_state(("pr", "9500")),
                         {"pr": 9500, "url": f"https://github.com/{REPO}/pull/9500", "state": "backport-open", "backport": 9600,
                          "backport_url": f"https://github.com/{REPO}/pull/9600"})

    def test_a_merged_backport_is_in_the_run_only_when_the_run_s_commit_has_it(self):
        backport = pr(9600, "release-5.0", "2026-11-12", "b9600", branch="backport/release-5.0/pr-9500")
        fix = pr(9500, merged="2026-11-10", merge_sha="m9500")
        before = line(FakeGitHub([fix], tested={"b9600"}, release_prs=[backport])).fix_state(("pr", "9500"))
        self.assertEqual((before["state"], before["backport"]), ("in-run", 9600))
        after = line(FakeGitHub([fix], release_prs=[backport])).fix_state(("pr", "9500"))
        self.assertEqual((after["state"], after["backport"]), ("after-run", 9600), "merged to the branch after the tag was cut")

    def test_a_backport_closed_without_a_merge_does_not_count(self):
        api = FakeGitHub([pr(9500, merged="2026-11-10", merge_sha="m9500")],
                         release_prs=[pr(9600, "release-5.0", branch="backport/release-5.0/pr-9500")])
        self.assertEqual(line(api).fix_state(("pr", "9500"))["state"], "needs-backport")

    def test_a_merged_backport_wins_over_an_open_one(self):
        api = FakeGitHub([pr(9500, merged="2026-11-10", merge_sha="m9500")],
                         release_prs=[pr(9700, "release-5.0", state="open", branch="backport-release-5.0-pr-9500"),
                                      pr(9600, "release-5.0", "2026-11-12", "b9600", branch="backport/release-5.0/pr-9500")])
        self.assertEqual(line(api).fix_state(("pr", "9500"))["backport"], 9600)

    def test_a_fix_that_is_not_merged_says_so(self):
        api = FakeGitHub([pr(9652, state="open"), pr(9653)])
        self.assertEqual(line(api).fix_state(("pr", "9652"))["state"], "not-merged")
        self.assertEqual(line(api).fix_state(("pr", "9653"))["state"], "unknown", "closed without a merge is no fix")

    def test_the_backport_itself_named_as_the_fix(self):
        api = FakeGitHub([pr(9600, "release-5.0", "2026-11-18", "b9600")])
        self.assertEqual(line(api).fix_state(("pr", "9600"))["state"], "after-run")
        api = FakeGitHub([pr(9600, "release-5.0", "2026-11-12", "b9600")], tested={"b9600"})
        self.assertEqual(line(api).fix_state(("pr", "9600"))["state"], "in-run")

    def test_a_commit_is_checked_itself_and_then_through_its_pull_request(self):
        self.assertEqual(line(FakeGitHub(tested={"abc1234"})).fix_state(("commit", "abc1234")), {"state": "in-run"})
        fix = pr(9500, merged="2026-11-10", merge_sha="abc1234def")
        api = FakeGitHub([fix], commit_prs={"ABC1234": [pr(9499, merged="2026-11-09", merge_sha="other"), fix]})
        found = line(api).fix_state(("commit", "ABC1234"))
        self.assertEqual((found["state"], found["pr"]), ("needs-backport", 9500), "the pull request whose merge commit it is")

    def test_a_commit_with_no_pull_request_is_looked_up_on_the_branch(self):
        self.assertEqual(line(FakeGitHub(on_branch={"abc1234"})).fix_state(("commit", "abc1234")), {"state": "after-run"})
        self.assertEqual(line(FakeGitHub()).fix_state(("commit", "abc1234")), {"state": "needs-backport"})

    def test_a_failed_read_is_unknown_and_warns(self):
        def api(path):
            raise subprocess.CalledProcessError(1, "gh")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(line(api).fix_state(("pr", "9500")), {"state": "unknown"})
        self.assertIn("::warning::could not read what release-5.0 has of 9500", err.getvalue())

    def test_the_branch_s_pull_requests_are_read_once_page_by_page(self):
        many = [pr(20000 + i, "release-5.0", branch=f"other-{i}") for i in range(100)] + [pr(9600, "release-5.0", state="open", branch="backport/release-5.0/pr-9500")]
        api = FakeGitHub([pr(9500, merged="2026-11-10", merge_sha="m9500"), pr(9501, merged="2026-11-10", merge_sha="m9501")], release_prs=many)
        rel = line(api)
        self.assertEqual(rel.fix_state(("pr", "9500"))["state"], "backport-open", "found on the second page")
        self.assertEqual(rel.fix_state(("pr", "9501"))["state"], "needs-backport")
        self.assertEqual(len([c for c in api.calls if "pulls?" in c]), 2, "two pages, read once for both fixes")


class WorkflowTest(unittest.TestCase):
    def test_a_release_run_is_started_by_a_person_and_gets_no_reruns_and_no_verification(self):
        with open(os.path.join(os.path.dirname(__file__), "..", "..", "..", "workflows", "flake-autopilot.yaml")) as f:
            text = f.read()
        self.assertIn("      ref:\n        description: \"Release branch or tag whose newest nightly run to triage", text)
        self.assertIn('echo "::error::set exactly one of run-id, issue-id and ref"', text)
        self.assertIn("group: flake-autopilot-${{ inputs.issue-id || inputs.run-id || inputs.ref || github.event.workflow_run.id }}", text)
        fetch = text[text.index("      - name: Resolve the nightly run and download its Ginkgo report"):text.index("      # Verdict per spec")]
        for wanted in ("REF: ${{ inputs.ref }}", "FLAKE_AUTOPILOT_RELEASE_BRANCHES: ${{ inputs.release-branches }}\n",
                       "ALLOW_DISPATCHED: ${{ github.event_name == 'workflow_dispatch' }}"):
            self.assertIn(wanted, fetch)
        self.assertNotIn("'release-5.0'", text, "the allowed release line has one default, in the fetch script")
        fix = text[text.index("  fix:\n"):text.index("  ticket-verdict:\n")]
        self.assertIn("          agent: ${{ needs.select.outputs.release != '' && 'qa-team-flake-fixer-triage' || 'qa-team-flake-fixer' }}\n", fix,
                      "a release run gets the agent without write tools, so it cannot open a pull request or file an issue whatever its answer says")
        self.assertIn("github.event.workflow_run.head_branch == 'main' &&", text, "the automatic trigger still reads main's nightlies only")
        self.assertIn('--release-ref "$REF_NAME" --release-branch "$RELEASE_BRANCH" --out "$WORK_DIR/nightly.json"', text)
        self.assertIn("      release: ${{ steps.report.outputs.release-branch || '' }}\n", text)
        self.assertIn("    if: needs.select.outputs.group-count > 0 && !inputs.skip-reruns && needs.select.outputs.release == ''\n", text)
        report = text[text.index("  report:\n"):]
        self.assertIn("      pull-requests: read\n", report, "the report reads the release branch's pull requests for the backport state")


if __name__ == "__main__":
    unittest.main()
