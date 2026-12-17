import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import ticket_group  # noqa: E402
import verify_fix  # noqa: E402
from collect_nightly import FAIL_STATES  # noqa: E402
from ticket_group import EVIDENCE_REPEAT, EVIDENCE_RUNS, GONE_NIGHTS, MAX_QUIET_MATCHES, absent_lately, build, closes_ticket, gone_reason, leaf_literals, merged_fixes, quiet_group, verdict_of, write_outputs, write_summary  # noqa: E402
from test_select_groups import outputs_of  # noqa: E402

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "ticket_group.py")
NAME = "Alpha does the thing"
BOT = {"login": "vcluster-qa-bot[bot]"}
RUNNER = "/home/runner/work/loft-enterprise/loft-enterprise/"


def window(n=5):
    return [{"run_id": 100 - i, "created_at": f"2026-11-{19 - i:02d}T00:00:00Z", "head_sha": f"sha{i}", "url": f"https://x/runs/{100 - i}", "report_found": True} for i in range(n)]


def spec(history, file="e2e/test_a.go", leaf="does the thing", labels=("feature: alpha", "core"), file_live=0):
    hist = list(history)
    win = window(max(len(hist), 5))
    failed = next((i for i, s in enumerate(hist) if s in FAIL_STATES), None)
    ran = next((i for i, s in enumerate(hist) if s not in ("absent", "no-report")), None)
    return {"full_name": NAME, "how": "exact", "file": file, "line": 10, "labels": list(labels), "containers": ["Alpha"], "leaf": leaf,
            "suite": "vCluster Platform E2E Suite", "container_specs": [NAME, "Alpha does more"], "history": hist,
            "fails_in_window": sum(1 for s in hist if s in FAIL_STATES), "passes_in_window": sum(1 for s in hist if s == "passed"),
            "in_latest": bool(hist) and hist[0] not in ("absent", "no-report"), "file_live": file_live, "last_failed": win[failed] if failed is not None else None,
            "last_ran": win[ran] if ran is not None else None}


def result(status="one", sp=None, matches=None):
    sp = sp if sp is not None else spec(["passed"] * 5)
    return {"ticket": {"id": "ENGQA-1", "url": "https://linear.app/loft/issue/ENGQA-1", "title": "Flaky: alpha", "requester": "u1"},
            "status": status, "spec": sp if status == "one" else None, "matches": matches if matches is not None else ([sp] if status == "one" else []),
            "match_count": len(matches) if matches is not None else (1 if status == "one" else 0), "window": window(), "matched_by": "spec-line"}


def github(items, files, error=subprocess.CalledProcessError(1, "gh"), branches=None):
    """A search that finds `items`, each PR's changed files from `files` (a name, or a dict with a renamed file's old
    path) and its branch from `branches`; `files` None fails the file read with `error`, a PR missing from `branches`
    fails the branch read. `api.calls` lists every path read."""
    def api(path):
        api.calls.append(path)
        if path.startswith("search/issues"):
            return {"items": items}
        if "/files" not in path:
            number = int(path.rsplit("/", 1)[1])
            if number not in (branches or {}):
                raise error
            return {"head": {"ref": branches[number]}}
        if files is None:
            raise error
        number, page = int(path.split("/pulls/")[1].split("/")[0]), int(path.rsplit("page=", 1)[1])
        return [f if isinstance(f, dict) else {"filename": f} for f in files.get(number, [])[(page - 1) * 100:page * 100]]
    api.calls = []
    return api


@contextlib.contextmanager
def reading(api):
    """The search and the file reads both answered by `api`."""
    with mock.patch("ticket_group.gh_api", side_effect=api), mock.patch("verify_fix.gh_api", side_effect=api):
        yield api


def report(state="failed", with_spec=True):
    sp = {"LeafNodeType": "It", "State": state, "LeafNodeText": "does the thing", "ContainerHierarchyTexts": ["Alpha"],
          "ContainerHierarchyLabels": [["feature: alpha"]], "LeafNodeLabels": ["core"],
          "LeafNodeLocation": {"FileName": RUNNER + "e2e/test_a.go", "LineNumber": 10},
          "Failure": {"Message": "boom at the thing", "Location": {"FileName": RUNNER + "e2e/test_a.go", "LineNumber": 14}},
          "ParallelProcess": 1, "NumAttempts": 1, "StartTime": "2026-11-15T00:10:00Z", "EndTime": "2026-11-15T00:11:00Z",
          "ReportEntries": [{"Name": "pods", "Value": {"Representation": "pod list here"}}]}
    other = dict(sp, LeafNodeText="does more", State="passed", Failure=None, ReportEntries=[], StartTime="2026-11-15T00:10:20Z", EndTime="2026-11-15T00:10:50Z", ParallelProcess=2)
    return [{"SuiteDescription": "vCluster Platform E2E Suite", "SuiteSucceeded": state == "passed", "SpecReports": [other] + ([sp] if with_spec else [])}]


class EvidenceRepeatTest(unittest.TestCase):
    def test_the_evidence_runs_repeat_only_where_the_e2e_workflow_can(self):
        failure = {"labels": ["feature: deletion"], "full_name": "Deletion blocks", "file": "e2e/x.go", "failure_message": "", "state": "failed"}
        with mock.patch.object(ticket_group, "quiet_failure", lambda spec: failure):
            g = ticket_group.quiet_group({})
            self.assertEqual((g["repeat"], g["reruns"]), (ticket_group.EVIDENCE_REPEAT, ticket_group.EVIDENCE_RUNS))
            with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_E2E_OPTIONAL_INPUTS": "compose-with-pr"}, clear=False):
                g = ticket_group.quiet_group({})
                self.assertEqual((g["repeat"], g["reruns"]), (0, ticket_group.EVIDENCE_RUNS), "no ginkgo-repeat input: one pass a run, and the evidence says so")
                self.assertIn("1 passes", g["rerun_reason"])


class HelpersTest(unittest.TestCase):
    def test_absent_lately_looks_only_at_nights_with_a_report(self):
        win = window(10)
        win[1]["report_found"] = False
        gone = spec(["absent", "no-report", "absent", "absent", "passed", "passed", "passed", "passed", "passed", "passed"])
        self.assertEqual(GONE_NIGHTS, 3)
        self.assertTrue(absent_lately(gone, win))
        self.assertFalse(absent_lately(spec(["absent", "absent", "passed"] + ["passed"] * 7), win), "present within the last report nights")
        self.assertFalse(absent_lately(gone, [dict(w, report_found=False) for w in win]), "no report at all proves nothing")

    def test_leaf_literals_counts_the_quoted_text_in_the_file(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "e2e"))
            with open(os.path.join(root, "e2e", "test_a.go"), "w") as f:
                f.write('It("does the thing", func() {})\nIt("does the thing", func() {})\nIt("does the thing again", func() {})\n')
            self.assertEqual(leaf_literals(spec([]), root), 2)
            self.assertEqual(leaf_literals(spec([], leaf="does another thing"), root), 0)
            self.assertEqual(leaf_literals(spec([], file="e2e/gone.go"), root), -1)
            self.assertEqual(leaf_literals(spec([], file=None), root), -1)

    def test_gone_reason(self):
        absent = ["absent"] * 5
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "e2e"))
            with open(os.path.join(root, "e2e", "test_a.go"), "w") as f:
                f.write('Context("A", func() { It("does the thing", func() {}) })\n')
            self.assertEqual(gone_reason(spec(["passed"] * 5), window(), root), "", "still in the reports")
            self.assertIn("is not at main's head", gone_reason(spec(absent, file="e2e/gone.go"), window(), root))
            self.assertIn("2 other spec(s) of `e2e/test_a.go` ran in the newest one: removed or renamed", gone_reason(spec(absent, file_live=2), window(), root), "a twin leaf in the file does not save a spec its siblings outlived")
            left = spec(["absent", "absent", "absent", "passed", "passed"], leaf="does another thing")
            before = {"content": base64.b64encode(b'It("does another thing", func() {})').decode()}
            with mock.patch.object(ticket_group, "gh_api", return_value=before) as api:
                self.assertIn("its text is not in `e2e/test_a.go`", gone_reason(left, window(), root, "o/r"), "a literal when it last ran, not one now")
            api.assert_called_once_with("repos/o/r/contents/e2e/test_a.go?ref=sha3")
            built = {"content": base64.b64encode(b'It("does another "+tc.summary, func() {})').decode()}
            with mock.patch.object(ticket_group, "gh_api", return_value=built):
                self.assertEqual(gone_reason(left, window(), root, "o/r"), "", "a leaf built at runtime was never a literal: the suite may just not be running")
            with mock.patch.object(ticket_group, "gh_api", side_effect=subprocess.CalledProcessError(1, "gh")), mock.patch("sys.stderr"):
                self.assertEqual(gone_reason(left, window(), root, "o/r"), "", "an unreadable file leaves it to the evidence runs")
            with mock.patch.object(ticket_group, "gh_api") as api:
                self.assertEqual(gone_reason(spec(absent, leaf="does another thing"), window(), root, "o/r"), "", "no nightly in the window ran it, nothing to compare with")
            api.assert_not_called()
            self.assertEqual(gone_reason(spec(absent), window(), root), "", "alone in its file and still a literal there: the suite may just not be running")

    def test_merged_fixes_confirms_the_search_on_the_text(self):
        items = [{"number": 7, "html_url": "https://x/pull/7", "title": "fix: alpha", "body": "Fixes ENGQA-1", "pull_request": {"merged_at": "2026-11-10T00:00:00Z"}},
                 {"number": 8, "html_url": "https://x/pull/8", "title": "unrelated", "body": "mentions `Alpha does the thing with more`", "pull_request": {"merged_at": "2026-11-12T00:00:00Z"}},
                 {"number": 9, "html_url": "https://x/pull/9", "title": "fix: alpha again", "body": "Spec `Alpha does the thing`", "pull_request": {"merged_at": "2026-11-14T00:00:00Z"}},
                 {"number": 10, "html_url": "https://x/pull/10", "title": "ci: the ticket mode", "body": "Part of ENGQA-1. Replayed on ENGQA-1 and ENGQA-12: ENGQA-1 is quiet", "pull_request": {"merged_at": "2026-11-16T00:00:00Z"}},
                 {"number": 11, "html_url": "https://x/pull/11", "title": "fix: other", "body": "Fixes ENGQA-12", "pull_request": {"merged_at": "2026-11-17T00:00:00Z"}}]
        with reading(github(items, {9: ["e2e/test_a.go"]})) as api:
            fixes = merged_fixes("o/r", "ENGQA-1", spec([]))
        self.assertEqual([p["number"] for p in fixes], [9, 7], "newest first; a mention, a longer id or a longer spec name is no fix")
        searches = [c for c in api.calls if c.startswith("search/")]
        self.assertIn("%22ENGQA-1%22", searches[0])
        self.assertIn("%22does%20the%20thing%22", searches[1])

    def test_a_pr_that_names_the_spec_only_in_an_example_or_changes_only_ci_is_no_fix(self):
        merged = {"pull_request": {"merged_at": "2026-11-26T00:00:00Z"}}
        items = [dict(merged, number=21, title="ci: clearer comments", body=f"After:\n\n> - **Test:** `{NAME}`\n> - **Ticket:** moved"),
                 dict(merged, number=22, title="ci: a report", body=f"```\n• `{NAME}` failed\n```\nPart of ENGQA-9"),
                 dict(merged, number=23, title="ci: nightly timeout", body=f"Gives `{NAME}` more time."),
                 dict(merged, number=24, title="ci: nightly runner", body="Fixes ENGQA-1"),
                 dict(merged, number=25, title="fix: alpha", body=f"> Before\n\nFixes `{NAME}`."),
                 dict(merged, number=26, title="ci: example", body="> Fixes ENGQA-1"),
                 dict(merged, number=27, title="fix: big", body=f"Fixes `{NAME}`."),
                 dict(merged, number=28, title="ci: indented", body=f"- After:\n  > - **Test:** `{NAME}`"),
                 dict(merged, number=29, title="ci: nested", body=f"- a report:\n  ```\n  `{NAME}`\n  ```"),
                 dict(merged, number=30, title="fix: between", body=f"```\nlog one\n```\nFixes `{NAME}`.\n```\nlog two\n```"),
                 dict(merged, number=31, title="fix(e2e): beta", body=f"## Spec\n`Beta does it`\n\n## Verification\n- run 2 failed on `{NAME}`, outside this fix", user=BOT),
                 dict(merged, number=32, title="fix(e2e): alpha", body=f"Opened by the bot.\n\n## Spec\n`{NAME}`\n\n## Root cause\nThe wait is short.", user=BOT),
                 dict(merged, number=33, title="test: move alpha", body=f"Moves `{NAME}`."),
                 dict(merged, number=34, title="fix: alpha cleanup", body=f"## Spec\nThe cluster is deleted once.\n\n## What changed\n`{NAME}` waits for the delete.", user={"login": "someone"}),
                 dict(merged, number=35, title="ci: tilde example", body="~~~markdown\nFixes ENGQA-1\n~~~"),
                 dict(merged, number=36, title="ci: a bot PR example", body=f"Like this:\n\n```\n## Spec\n`{NAME}`\n```\n\nChanges the bot prompt."),
                 dict(merged, number=37, title="fix(e2e): beta", body=f"## Spec\n`Beta does it`\n\n## Verification\n- run 2 failed on `{NAME}`, outside this fix", user=BOT),
                 dict(merged, number=38, title="ci: long fence", body=f"````\n```\nFixes ENGQA-1\n```\n`{NAME}`\n````"),
                 dict(merged, number=39, title="ci: open fence", body=f"Log:\n~~~\n`{NAME}` failed"),
                 dict(merged, number=40, title="fix(e2e): gamma", body="## Spec\n`Gamma does the thing twice`", user=BOT),
                 dict(merged, number=41, title="ci: runner excerpt", body="- Runner excerpt:\n\n  ```text\n  runner exited\n\nFixes ENGQA-1"),
                 dict(merged, number=42, title="ci: bullet fence", body="- ~~~\n  Fixes ENGQA-1\n  ~~~"),
                 dict(merged, number=43, title="ci: numbered fence", body="1. ```\n   Fixes ENGQA-1\n   ```"),
                 dict(merged, number=44, title="ci: bullet quote", body="- > Fixes ENGQA-1")]
        files = {21: [".github/scripts/a.py"], 22: [".github/a.yaml"], 23: [".github/workflows/e2e-ginkgo-nightly.yaml"], 25: ["e2e/test_a.go"],
                 27: [f".github/f{i}.py" for i in range(100)] + ["pkg/x.go"], 28: ["e2e/x.go"], 29: ["e2e/x.go"], 30: ["e2e/test_a.go"], 31: ["e2e/test_b.go"],
                 32: ["e2e/test_a.go"], 33: [{"filename": ".github/old/test_a.go", "previous_filename": "e2e/test_a.go"}], 34: ["e2e/test_a.go"],
                 35: [".github/a.md"], 36: ["e2e/x.go"], 37: ["e2e/test_b.go"], 38: ["e2e/x.go"], 39: ["e2e/x.go"]}
        with reading(github(items, files, branches={31: "flake-fixer/1-beta", 32: "flake-fixer/2-alpha"})) as api:
            fixes = merged_fixes("o/r", "ENGQA-1", spec([]))
        self.assertEqual(sorted(p["number"] for p in fixes), [24, 25, 27, 30, 32, 33, 34, 41],
                         "a spec named in a quote or a code block, even indented, under a list item, in a ~~~ or a longer fence or one never closed, "
                         "in the fixer PR's verification, or by a PR that changes only CI files, is no fix; a closing line is, whatever it changes, "
                         "unless it sits in a fence; a file moved out of the code counts as a change; a person's PR counts its whole body, "
                         "whatever its headings; the fixer's PR whose branch cannot be read does not count by name; a fence or a quote in a list "
                         "item ends with the item, and one right after the list marker is still a fence or a quote")
        self.assertEqual([c for c in api.calls if "/files" not in c and not c.startswith("search/")], ["repos/o/r/pulls/31", "repos/o/r/pulls/32", "repos/o/r/pulls/37"],
                         "the branch is read only for a PR the bot opened that names the spec somewhere")
        reads = [c for c in api.calls if "/files" in c]
        self.assertEqual(reads[:4], ["repos/o/r/pulls/23/files?per_page=100&page=1", "repos/o/r/pulls/25/files?per_page=100&page=1",
                                     "repos/o/r/pulls/27/files?per_page=100&page=1", "repos/o/r/pulls/27/files?per_page=100&page=2"],
                         "files are read only for a name match, once per PR, page by page")
        self.assertFalse([c for c in reads if "/pulls/28/" in c or "/pulls/29/" in c or "/pulls/31/" in c], "no read for a name the PR never says in its own words")
        for error in (subprocess.CalledProcessError(1, "gh"), ValueError("not JSON"), RuntimeError("gh api failed")):
            with reading(github(items[4:5], None, error)), mock.patch("sys.stderr"):
                self.assertEqual(merged_fixes("o/r", "ENGQA-1", spec([])), [], f"files that cannot be read do not make a fix: {error!r}")
        failed = subprocess.CompletedProcess(["gh"], 1, "", "gh: Not Found (HTTP 404)")
        with mock.patch("ticket_group.gh_api", return_value={"items": items[4:5]}), mock.patch("rerun_specs.subprocess.run", return_value=failed) as run, mock.patch("sys.stderr"):
            self.assertEqual(merged_fixes("o/r", "ENGQA-1", spec([])), [], "a failed `gh` behind the file read is a warning, not a crash of the ticket run")
        self.assertIn("repos/o/r/pulls/25/files?per_page=100&page=1", run.call_args[0][0], "the real file read ran and failed")

    def test_a_closing_line_counts_only_where_github_shows_it(self):
        hidden = ("- - -\n  ~~~text\nFixes ENGQA-1\n~~~", "* * *\n  ```\nFixes ENGQA-1\n```", "- a\n- - -\n  ~~~\nFixes ENGQA-1\n~~~",
                  " 1.\n   ```\nFixes ENGQA-1\n```", "Steps\n2. run\n   ~~~\nFixes ENGQA-1\n~~~", "~~~\n    ~~~\nFixes ENGQA-1\n~~~",
                  "    ~~~text\n~~~\nFixes ENGQA-1\n~~~", "> a quote\nFixes ENGQA-1", "- > a quote\nFixes ENGQA-1", "    Fixes ENGQA-1",
                  "## Log\n    Fixes ENGQA-1", "-\n\n    Fixes ENGQA-1", "<!--\nFixes ENGQA-1\n-->", "> a quote\n> 1.\nFixes ENGQA-1",
                  "Text\n===\n    Fixes ENGQA-1", " text\n-\n     Fixes ENGQA-1", "  1. text\n2. ~~~\n     Fixes ENGQA-1", "<!--\n\n  Fixes ENGQA-1",
                  "  1.\n    Fixes ENGQA-1", "Adds the step. <!-- Fixes ENGQA-1 -->", "Adds the step. <!-- Fixes\nENGQA-1 -->", "Adds <!--\nFixes ENGQA-1\n-->")
        shown = ("    ```\nFixes ENGQA-1", "\t~~~\nFixes ENGQA-1", "<!--\n```\n-->\nFixes ENGQA-1", "> a quote\n\nFixes ENGQA-1",
                 "> a quote\n- Fixes ENGQA-1", "Text\n---\nFixes ENGQA-1", ">     code\nFixes ENGQA-1", "-\n  \n    Fixes ENGQA-1",
                 "    - > q\nFixes ENGQA-1", "    > q\nFixes ENGQA-1", "-     ~~~\n    Fixes ENGQA-1", "> > q\n-\nFixes ENGQA-1", "<!-- c -->\nFixes ENGQA-1",
                 "Fixes ENGQA-1 <!-- the ticket -->", "Adds <!-- a\n\nFixes ENGQA-1 -->")
        for body in hidden + shown:
            item = {"number": 45, "html_url": "https://x/pull/45", "title": "ci: an example", "body": body, "pull_request": {"merged_at": "2026-11-26T00:00:00Z"}}
            with reading(github([item], {45: [".github/a.md"]})):
                found = [p["number"] for p in merged_fixes("o/r", "ENGQA-1", spec([]))]
            self.assertEqual(found, [45] if body in shown else [], f"{body!r}: GitHub {'shows' if body in shown else 'hides'} the closing line")
        ci = {"number": 46, "html_url": "https://x/pull/46", "title": "ci: an example", "body": hidden[0], "pull_request": {"merged_at": "2026-11-15T12:00:00Z"}}
        with reading(github([ci], {46: [".github/a.md"]})):
            v = verdict_of(result(sp=spec(["passed"] * 4 + ["failed"])), [], ".", "o/r")
        self.assertEqual(v["verdict"], "active", "a CI-only PR whose closing line sits in a fence after a thematic break does not fix the ticket")
        ci = {"number": 47, "html_url": "https://x/pull/47", "title": "ci: the step", "body": f"Adds a step for `{NAME}`. <!-- Fixes ENGQA-1 -->", "pull_request": {"merged_at": "2026-11-15T12:00:00Z"}}
        with reading(github([ci], {47: [".github/a.yaml"]})):
            v = verdict_of(result(sp=spec(["passed"] * 4 + ["failed"])), [], ".", "o/r")
        self.assertEqual(v["verdict"], "active", "a CI-only PR that names the spec and closes the ticket only inside an HTML comment does not fix it either")

    def test_merged_fixes_for_several_specs_finds_a_fix_for_any_of_them(self):
        two = [dict(spec([]), full_name=NAME), dict(spec([]), full_name="Alpha does more", leaf="does more"), dict(spec([]), full_name="Alpha does the thing twice")]
        items = [{"number": 9, "html_url": "https://x/pull/9", "title": "fix: alpha", "body": "Fixes `Alpha does more`", "pull_request": {"merged_at": "2026-11-14T00:00:00Z"}},
                 {"number": 10, "html_url": "https://x/pull/10", "title": "fix: beta", "body": "Fixes `Alpha does yet more`", "pull_request": {"merged_at": "2026-11-15T00:00:00Z"}}]
        with reading(github(items, {9: ["e2e/test_a.go"], 10: ["e2e/test_a.go"]})) as api:
            fixes = merged_fixes("o/r", "ENGQA-1", *two)
        self.assertEqual([p["number"] for p in fixes], [9], "a PR that names any one of the specs whole is a fix, another name is not")
        terms = [urllib.parse.unquote(c).split('"')[1] for c in api.calls if c.startswith("search/")]
        self.assertEqual(terms, ["ENGQA-1", "does the thing", "does more"], "one search for the ticket and one per distinct spec text")

    def test_closes_ticket(self):
        for text in ("Fixes ENGQA-1", "closes [ENGQA-1](https://linear.app/loft/issue/ENGQA-1)", "Resolved ENGQA-1.", "fix ENGQA-1 in the helper"):
            self.assertTrue(closes_ticket(text, "ENGQA-1"), text)
        for text in ("Part of ENGQA-1", "Fixes ENGQA-12", "ENGQA-1 is quiet", "Fixes ENGQA-10 and mentions ENGQA-1"):
            self.assertFalse(closes_ticket(text, "ENGQA-1"), text)

    def test_a_failed_search_is_a_warning_not_a_crash(self):
        with mock.patch("ticket_group.gh_api", side_effect=subprocess.CalledProcessError(1, "gh")):
            self.assertEqual(merged_fixes("o/r", "ENGQA-1", spec([])), [])


class VerdictTest(unittest.TestCase):
    def test_not_found_and_ambiguous(self):
        self.assertEqual(verdict_of(result("none"), [], ".", "o/r", fixes=[])["verdict"], "not-found")
        v = verdict_of(result("many", matches=[spec([]), dict(spec([]), full_name="Alpha does more")]), [], ".", "o/r", fixes=[])
        self.assertEqual((v["verdict"], v["matches"]), ("ambiguous", [NAME, "Alpha does more"]))
        self.assertNotIn("pick_reason", v)
        asked = dict(result("many", matches=[spec([]), dict(spec([]), full_name="Alpha does more")]), pick_reason="A provider name would decide.", pick_guess=NAME)
        v = verdict_of(asked, [], ".", "o/r", fixes=[])
        self.assertEqual((v["verdict"], v["pick_reason"], v["pick_guess"]), ("ambiguous", "A provider name would decide.", NAME), "what the fixer said travels to the answer")

    def test_a_fix_the_fixer_found_needs_a_recorded_pass_in_every_nightly_since(self):
        pr = {"number": 7, "url": "https://x/pull/7", "title": "fix", "merged_at": "2026-11-10T12:00:00Z"}
        window = [{"run_id": 300 - i, "created_at": f"2026-11-{19 - i:02d}T00:00:00Z", "report_found": True} for i in range(12)]
        held = {"history": ["passed"] * 9 + ["passed", "failed", "passed"]}
        self.assertEqual(ticket_group.fixed_verdict(held, window, pr, every=True)["pr"]["passed_since"], 9)
        for why, since in (("three passes, then six skipped nightlies", ["skipped"] * 6 + ["passed"] * 3), ("three passes, then six nightlies without a report", ["no-report"] * 6 + ["passed"] * 3),
                           ("one pending night", ["passed"] * 4 + ["pending"] + ["passed"] * 4), ("absent from one report", ["passed"] * 4 + ["absent"] + ["passed"] * 4)):
            spec_ = {"history": since + ["passed", "failed", "passed"]}
            self.assertIsNone(ticket_group.fixed_verdict(spec_, window, pr, every=True), f"{why}: no evidence that the fix holds, the ticket stays open")
            self.assertEqual(ticket_group.fixed_verdict(spec_, window, pr)["verdict"], "fixed", f"{why}: a merged fix that names the ticket still counts failures and passes, as before")
        self.assertIsNone(ticket_group.fixed_verdict({"history": ["passed", "passed"] + ["passed"] * 10}, window, dict(pr, merged_at="2026-11-17T12:00:00Z"), every=True), "two passes are too few either way")

    def test_the_bots_own_fix_pr_passes_on_its_status_line(self):
        opened = "Opened by the flake fixer bot after nightly run [1](https://x/runs/1).\n\n## Spec\n`Alpha does the thing`\n"
        body = verify_fix.with_status(opened, "🙋 **Status:** draft, needs a person. The fixer did not revise after round 2, see the last comment.")
        block = body[:body.index("Opened by")]
        own = {"number": 5, "url": "https://x/pull/5", "title": "test(e2e): alpha", "body": body, "branch": "flake-fixer/1-alpha", "author": "vcluster-qa-bot[bot]"}
        v = verdict_of(result(), [own], ".", "o/r", fixes=[])
        self.assertEqual((v["verdict"], v["pr"]["status"]), ("in-flight", "draft, needs a person. The fixer did not revise after round 2, see the last comment."))
        self.assertEqual(verdict_of(result(), [dict(own, body=body.replace("\n", "\r\n"))], ".", "o/r", fixes=[])["pr"]["status"], v["pr"]["status"], "GitHub may hand the body back with CRLF")
        for why, pr in (("a person's PR on the bot's branch prefix", dict(own, author="someone")), ("the bot's PR on another branch", dict(own, branch="feature/x")),
                        ("a PR read from a file without branch and author", {k: own[k] for k in ("number", "url", "title", "body")}),
                        ("a status block that is not on top", dict(own, body="## Spec\n`Alpha does the thing`\n\n" + block)),
                        ("no status block", dict(own, body="## Spec\n`Alpha does the thing`\n"))):
            v = verdict_of(result(), [pr], ".", "o/r", fixes=[])
            self.assertEqual((v["verdict"], "status" in v["pr"]), ("in-flight", False), f"{why}: its text is a person's, it is not posted as the bot's words")
        long = dict(own, body=body.replace("see the last comment.", "x" * 400))
        self.assertEqual(len(verdict_of(result(), [long], ".", "o/r", fixes=[])["pr"]["status"]), 300)
        crashed = verify_fix.with_status(opened, "🙋 **Status:** draft, needs a person. The verification crashed: exit status 1\nstderr: boom, see the last comment.")
        self.assertEqual(verdict_of(result(), [dict(own, body=crashed)], ".", "o/r", fixes=[])["pr"]["status"],
                         "draft, needs a person. The verification crashed: exit status 1 stderr: boom, see the last comment.", "a status that runs over two lines is read whole, on one line")
        for last_round, why in ((False, "the fixer is revising"), (True, "needs a person")):
            text = verify_fix.status_text({"verdict": "failed", "round": 2}, last_round)
            self.assertIn(why, verdict_of(result(), [dict(own, body=verify_fix.with_status(opened, text))], ".", "o/r", fixes=[])["pr"]["status"], "every status the verification writes is read")

    def test_an_open_pr_naming_the_spec_is_in_flight(self):
        prs = [{"number": 5, "url": "https://x/pull/5", "title": "fix", "body": "Spec `Alpha does the thing`"}]
        v = verdict_of(result(), prs, ".", "o/r", fixes=[])
        self.assertEqual((v["verdict"], v["pr"]["number"]), ("in-flight", 5))
        closing = [{"number": 6, "url": "https://x/pull/6", "title": "fix: alpha", "body": "## Which issue(s) does this PR fix\nFixes ENGQA-1\n"}]
        self.assertEqual(verdict_of(result(), closing, ".", "o/r", fixes=[])["verdict"], "in-flight", "a template-style open PR that closes the ticket is in flight too")
        fixer = {"branch": "flake-fixer/1-beta", "author": "vcluster-qa-bot[bot]"}
        beta = f"## Spec\n`Beta does it`\n\n## Verification\n- run 2 failed on `{NAME}`, outside this fix"
        for why, body, by in (("a quoted example", f"After:\n\n> - **Test:** `{NAME}`", {}), ("a quoted closing line", "> Fixes ENGQA-1", {}),
                              ("a closing line in a ~~~ fence", "~~~\nFixes ENGQA-1\n~~~", {}), ("a bot PR's example in a fence", f"```\n## Spec\n`{NAME}`\n```", {}),
                              ("the fixer PR's verification", beta, fixer)):
            other = [dict({"number": 8, "url": "https://x/pull/8", "title": "ci: comments", "body": body}, **by)]
            self.assertEqual(verdict_of(result(), other, ".", "o/r", fixes=[])["verdict"], "quiet", f"{why} is not a fix in flight")
        for why, by in (("a person's PR with a Spec heading", {"author": "someone", "branch": "fix/alpha"}), ("a PR read from a file without branch and author", {})):
            v = verdict_of(result(), [dict({"number": 10, "url": "https://x/pull/10", "title": "fix: alpha", "body": beta}, **by)], ".", "o/r", fixes=[])
            self.assertEqual(v["verdict"], "in-flight", f"{why}: its whole body counts")
        own = [dict({"number": 9, "url": "https://x/pull/9", "title": "fix(e2e): alpha", "body": f"## Spec\n`{NAME}`\n\n## Verification\n- green"}, **fixer)]
        self.assertEqual(verdict_of(result(), own, ".", "o/r", fixes=[])["verdict"], "in-flight", "a bot PR whose Spec section names it is")
        self.assertNotIn("status", v["pr"], "a PR without the bot's status line carries none")
        mention = [{"number": 7, "url": "https://x/pull/7", "title": "ci", "body": "Part of ENGQA-1 and ENGQA-12"}]
        self.assertEqual(verdict_of(result(), mention, ".", "o/r", fixes=[])["verdict"], "quiet", "a mention is not a fix in flight")

    def test_gone_needs_the_reports_and_the_code_to_agree(self):
        absent = spec(["absent"] * 5)
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(verdict_of(result(sp=absent), [], root, "o/r", fixes=[])["verdict"], "gone")
            os.makedirs(os.path.join(root, "e2e"))
            with open(os.path.join(root, "e2e", "test_a.go"), "w") as f:
                f.write('It("does the thing", func() {})\n')
            self.assertEqual(verdict_of(result(sp=absent), [], root, "o/r", fixes=[])["verdict"], "quiet", "alone in its file and still in the code: the reports alone do not make it gone")
            v = verdict_of(result(sp=spec(["absent"] * 5, file_live=1)), [], root, "o/r", fixes=[])
            self.assertEqual((v["verdict"], "removed or renamed" in v["reason"]), ("gone", True))

    def test_a_runtime_built_leaf_in_a_suite_that_stopped_running_is_not_gone(self):
        stopped = spec(["absent", "absent", "absent", "passed", "passed"], leaf="rejects an instance that has no owner")
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "e2e"))
            with open(os.path.join(root, "e2e", "test_a.go"), "w") as f:
                f.write('It("rejects an instance that "+tc.summary, func() {})\n')
            same = {"content": base64.b64encode(b'It("rejects an instance that "+tc.summary, func() {})').decode()}
            with mock.patch.object(ticket_group, "gh_api", return_value=same):
                v = verdict_of(result(sp=stopped), [], root, "o/r", fixes=[])
            self.assertEqual(v["verdict"], "quiet", "the evidence runs decide, the ticket is not canceled on a text that was never in the file")
            had = {"content": base64.b64encode(b'It("rejects an instance that has no owner", func() {})').decode()}
            with mock.patch.object(ticket_group, "gh_api", return_value=had):
                v = verdict_of(result(sp=stopped), [], root, "o/r", fixes=[])
            self.assertEqual((v["verdict"], "its text is not in `e2e/test_a.go` at main's head" in v["reason"]), ("gone", True))

    def test_fixed_needs_passes_after_the_merge_and_no_failure(self):
        fix = [{"number": 7, "url": "https://x/pull/7", "title": "fix", "merged_at": "2026-11-16T12:00:00Z"}]
        v = verdict_of(result(sp=spec(["passed", "passed", "passed", "failed", "failed"])), [], ".", "o/r", fixes=fix)
        self.assertEqual((v["verdict"], v["pr"]["number"], v["pr"]["passed_since"]), ("fixed", 7, 3))
        v = verdict_of(result(sp=spec(["passed", "passed", "passed", "failed", "passed", "passed", "passed"])), [], ".", "o/r", fixes=[dict(fix[0], merged_at="2026-11-14T12:00:00Z")])
        self.assertEqual((v["verdict"], v["attempted_fix"]["failed_since"], v["attempted_fix"]["passed_since"]), ("active", 1, 4), "a failure after the merge means the fix did not take, however many passes")
        v = verdict_of(result(sp=spec(["passed", "passed", "absent", "passed", "passed"])), [], ".", "o/r", fixes=fix)
        self.assertEqual((v["verdict"], v["attempted_fix"]["passed_since"]), ("quiet", 2), "two passes since are not enough, the evidence runs decide")

    def test_a_ticket_about_another_repository_is_not_covered(self):
        r = result("none")
        r["ticket"]["description"] = "Flaky E2E spec in `vcluster-pro`. File: `test/e2e_snapshot/test_snapshot_hosting.go:210`"
        self.assertEqual(verdict_of(r, [], ".", "o/r", fixes=[])["verdict"], "not-covered")
        r["ticket"]["description"] = "run 30466414251 (vcluster#4037) at https://github.com/loft-sh/vcluster/actions/runs/30466414251"
        self.assertEqual(verdict_of(r, [], ".", "o/r", fixes=[])["verdict"], "not-covered")
        r["ticket"]["description"] = "nothing useful"
        self.assertEqual(verdict_of(r, [], ".", "o/r", fixes=[])["verdict"], "not-found")
        r["ticket"]["description"] = "Flaky E2E spec in `vcluster-pro`"
        self.assertEqual(verdict_of(r, [], ".", "o/r", fixes=[])["verdict"], "not-found", "only a link to the other repository says the ticket is about it")
        r["ticket"]["description"] = "Spec at `test/e2e_snapshot/test_snapshot_hosting.go:210` fails"
        self.assertEqual(verdict_of(r, [], ".", "o/r", fixes=[])["verdict"], "not-covered", "a test/e2e_ path alone names the other repository")
        matched = result()
        matched["ticket"]["description"] = "Spec `Alpha does the thing` at `test/e2e_snapshot/test_snapshot_hosting.go:210` fails"
        self.assertEqual(verdict_of(matched, [], ".", "o/r", fixes=[])["verdict"], "not-covered", "the other repository's path wins over a name that also exists here")

    def test_another_repository_is_the_one_the_run_does_not_work_in(self):
        r = result()
        r["ticket"]["description"] = "Run: https://github.com/loft-sh/vcluster-pro/actions/runs/18792025981\nSpec `Alpha does the thing` at `test/e2e_snapshot/test_snapshot_hosting.go:210`"
        self.assertNotEqual(verdict_of(r, [], ".", "loft-sh/vcluster-pro", fixes=[])["verdict"], "not-covered", "a vcluster-pro run and an OSS test path are this repository's when the run works in vcluster-pro")
        r["ticket"]["description"] = "Run: https://github.com/loft-sh/loft-enterprise/actions/runs/18792025981\nSpec `Alpha does the thing`"
        v = verdict_of(r, [], ".", "loft-sh/vcluster-pro", fixes=[])
        self.assertEqual((v["verdict"], v["reason"]), ("not-covered", "the ticket is about another repository's tests; only the loft-sh/vcluster-pro nightly is covered"))
        none = result("none")
        none["ticket"]["description"] = "Flaky E2E spec in `vcluster-pro`"
        self.assertEqual(verdict_of(none, [], ".", "loft-sh/vcluster-pro", fixes=[])["verdict"], "not-found", "its own name is no other repository")
        none["ticket"]["description"] = "See https://github.com/loft-sh/loft-enterprise/blob/main/e2e/x.go"
        self.assertEqual(verdict_of(none, [], ".", "loft-sh/vcluster-pro", fixes=[])["verdict"], "not-covered")
        none["ticket"]["description"] = "Fails in `staging/github.com/loft-sh/vcluster/e2e/test_coredns/coredns.go`, reported as `vendor/github.com/loft-sh/vcluster/e2e/test_coredns/coredns.go`"
        self.assertEqual(verdict_of(none, [], ".", "loft-sh/vcluster-pro", fixes=[])["verdict"], "not-found",
                         "a local path that contains a repository's name is no link to it: the staged OSS tree is this nightly's own")
        none["ticket"]["description"] = "Flaky E2E spec in `loft-enterprise`, see github.com/loft-sh/loft-enterprise"
        self.assertEqual(verdict_of(none, [], ".", "loft-sh/vcluster-pro", fixes=[])["verdict"], "not-found", "a bare name or a bare host is no link either")

    def test_another_repository_run_wins_over_a_matching_spec_name(self):
        r = result()
        r["ticket"]["description"] = "Run: https://github.com/loft-sh/vcluster-pro/actions/runs/18792025981/job/53625459818\nSpec `Alpha does the thing`"
        self.assertEqual(verdict_of(r, [], ".", "o/r", fixes=[])["verdict"], "not-covered")
        r["ticket"]["description"] = "The helper imports github.com/loft-sh/vcluster/pkg/util and the spec `Alpha does the thing` fails"
        self.assertEqual(verdict_of(r, [], ".", "o/r", fixes=[])["verdict"], "quiet", "an import path is not another repository's run")

    def test_quiet_and_active(self):
        v = verdict_of(result(), [], ".", "o/r", fixes=[])
        self.assertEqual((v["verdict"], v["reason"]), ("quiet", "no failure in the last 5 nightlies, 5 passes"))
        v = verdict_of(result(sp=spec(["passed", "failed", "passed", "passed", "passed"])), [], ".", "o/r", fixes=[])
        self.assertEqual((v["verdict"], v["reason"]), ("active", "failed 1 of the last 5 nightlies, last on 2026-11-18"))

    def test_a_spec_the_nightly_does_not_run_is_not_running(self):
        v = verdict_of(result(sp=spec(["pending"] * 5)), [], ".", "o/r", fixes=[])
        self.assertEqual((v["verdict"], v["reason"]), ("not-running", "the nightly does not run it: the newest nightly that has it, 2026-11-19, reports it pending, marked not to run (`PIt`, `PDescribe` or `Pending`); 0 passes in the last 5 nightlies"))
        v = verdict_of(result(sp=spec(["skipped"] * 5)), [], ".", "o/r", fixes=[])
        self.assertEqual((v["verdict"], v["reason"]), ("not-running", "the nightly does not run it: the newest nightly that has it, 2026-11-19, reports it skipped, left out by the nightly's label filter or a `Skip`; 0 passes in the last 5 nightlies"))
        v = verdict_of(result(sp=spec(["absent", "pending", "passed", "passed", "passed"])), [], ".", "o/r", fixes=[])
        self.assertEqual((v["verdict"], v["reason"]), ("not-running", "the nightly does not run it: the newest nightly that has it, 2026-11-18, reports it pending, marked not to run (`PIt`, `PDescribe` or `Pending`); 3 passes in the last 5 nightlies"), "older passes do not help, the evidence runs at main's head could not run it")
        self.assertEqual(verdict_of(result(sp=spec(["passed", "pending", "pending", "pending", "pending"])), [], ".", "o/r", fixes=[])["verdict"], "quiet", "it runs again in the newest nightly")


class GroupTest(unittest.TestCase):
    def test_a_ticket_that_fits_several_quiet_specs_runs_them_all(self):
        names = [NAME, "Alpha does more", "Alpha does a third", "Alpha does a fourth"]
        quiet = [dict(spec(["passed"] * 5), full_name=n) for n in names]
        v = verdict_of(dict(result("many", matches=quiet), pick_reason="The same cleanup covers all 4."), [], ".", "o/r", fixes=[])
        self.assertEqual((v["verdict"], v["matches"]), ("quiet", names))
        self.assertEqual(v["reason"], "4 specs match the ticket and none failed in the last 5 nightlies, so all of them get evidence runs")
        with mock.patch("ticket_group.run_jobs", return_value=[]):
            verdict, nightly, groups = build(result("many", matches=quiet), [], ".", "o/r", "nightly.yaml", "sha", fixes=[])
        (g,) = groups["selected"]
        self.assertEqual((verdict["verdict"], [s["full_name"] for s in g["specs"]], g["filter"], g["reruns"], nightly["latest_run"]["head_sha"]),
                         ("quiet", names, "feature: containsAny alpha", EVIDENCE_RUNS, "sha"))
        failed = dict(quiet[0], history=["passed", "failed", "passed", "passed", "passed"], fails_in_window=1)
        for why, matches in (("one failed in the window", [failed] + quiet[1:]), ("the nightly skips one", [dict(quiet[0], history=["skipped"] * 5)] + quiet[1:]),
                             ("one never ran", [dict(quiet[0], history=["absent"] * 5)] + quiet[1:]), ("another feature", [dict(quiet[0], labels=["feature: beta"])] + quiet[1:]),
                             ("too many to run", [dict(quiet[0], full_name=f"Alpha {i}") for i in range(MAX_QUIET_MATCHES + 1)]),
                             ("no feature filter", [dict(q, labels=["pr", "core"]) for q in quiet])):
            self.assertEqual(verdict_of(result("many", matches=matches), [], ".", "o/r", fixes=[])["verdict"], "ambiguous", why)
        gone = dict(quiet[0], history=["absent", "absent", "absent", "passed", "passed"])
        self.assertEqual(verdict_of(result("many", matches=[gone] + quiet[1:]), [], ".", "o/r", fixes=[])["verdict"], "ambiguous", "one left the latest reports")
        merged = {"number": 9, "url": "https://x/pull/9", "title": "fix", "merged_at": "2026-11-01T00:00:00Z"}
        opened = [{"number": 6, "url": "https://x/pull/6", "title": "fix: alpha", "body": "Fixes ENGQA-1"}]
        naming = [{"number": 7, "url": "https://x/pull/7", "title": "fix", "body": "Spec `Alpha does a third`"}]
        for why, prs, fixed in (("an open PR closes the ticket", opened, []), ("an open PR names one of them", naming, []), ("a merged fix", [], [merged])):
            self.assertEqual(verdict_of(result("many", matches=quiet), prs, ".", "o/r", fixes=fixed)["verdict"], "ambiguous",
                             f"{why}: green runs would cancel a ticket that is being or was fixed, the one-test path answers that")
        with mock.patch("ticket_group.merged_fixes", return_value=[]) as looked:
            self.assertEqual(verdict_of(result("many", matches=quiet), [], ".", "o/r")["verdict"], "quiet")
        looked.assert_called_once_with("o/r", "ENGQA-1", *quiet)
        later = [dict(q, leaf=n.split(" ", 1)[1]) for q, n in zip(quiet, names)]
        merged_later = {"number": 9, "html_url": "https://x/pull/9", "title": "fix: alpha", "body": "Fixes `Alpha does more`", "pull_request": {"merged_at": "2026-11-01T00:00:00Z"}}
        with reading(github([merged_later], {9: ["e2e/test_a.go"]})) as api:
            self.assertEqual(verdict_of(result("many", matches=later), [], ".", "o/r")["verdict"], "ambiguous",
                             "a merged fix for the second test keeps the ticket open too; a Spec: line for it answers `fixed`")
        self.assertIn("does%20more", [c for c in api.calls if c.startswith("search/")][2], "the second test's text is searched too")
        self.assertEqual(ticket_group.quiet_matches(quiet[:1], window()), [], "one test takes the one-test path")
        most = [dict(quiet[0], full_name=f"Alpha {i}") for i in range(MAX_QUIET_MATCHES)]
        self.assertEqual(verdict_of(result("many", matches=most), [], ".", "o/r", fixes=[])["verdict"], "quiet", f"{MAX_QUIET_MATCHES} specs still run")

    def test_quiet_group_runs_the_feature_filter_with_extra_passes(self):
        g = quiet_group(spec(["passed"] * 5))
        self.assertEqual((g["label"], g["filter"], g["reruns"], g["repeat"]), ("feature: alpha", "feature: containsAny alpha", EVIDENCE_RUNS, EVIDENCE_REPEAT))
        self.assertEqual((g["specs"][0]["full_name"], g["specs"][0]["container_specs"], g["specs"][0]["suite"], g["specs"][0]["category"]), (NAME, [NAME, "Alpha does more"], "vCluster Platform E2E Suite", "quiet"))
        self.assertIn(f"{EVIDENCE_REPEAT + 1} passes each", g["rerun_reason"])

    def test_an_unlabeled_quiet_spec_gets_no_evidence_run(self):
        g = quiet_group(spec(["passed"] * 5, labels=("pr", "core")))
        self.assertEqual((g["label"], g["filter"], g["reruns"], g["repeat"]), ("unlabeled", "", 0, 0))

    def test_a_not_running_build_dispatches_no_evidence_run(self):
        with mock.patch.object(ticket_group, "run_jobs") as jobs:
            verdict, nightly, groups = build(result(sp=spec(["skipped"] * 5)), [], ".", "o/r", "e2e-ginkgo-nightly.yaml", "headsha", fixes=[])
        self.assertEqual((verdict["verdict"], nightly, groups["selected"], groups["run"]), ("not-running", None, [], {}))
        jobs.assert_not_called()

    def test_quiet_build_writes_a_stand_in_nightly_at_main_head_with_the_newest_nightly_jobs(self):
        jobs = [{"job_id": 1, "name": "Run Ginkgo E2E tests", "conclusion": "success", "url": "https://x/job/1", "labels": ["large-arm64-8_32-ubuntu2604"]}]
        with mock.patch("ticket_group.run_jobs", return_value=jobs) as rj:
            verdict, nightly, groups = build(result(), [], ".", "o/r", "nightly.yaml", "deadbeef" * 5, fixes=[])
        rj.assert_called_once_with("o/r", 100)
        self.assertEqual((verdict["verdict"], nightly["latest_run"]["head_sha"], nightly["latest_run"]["run_id"], nightly["failures"], nightly["latest_run"]["jobs"], nightly["rerun_marker"]), ("quiet", "deadbeef" * 5, None, [], jobs, "engqa-1"))
        self.assertEqual((len(groups["selected"]), groups["selected"][0]["repeat"], groups["run"]["run_id"]), (1, EVIDENCE_REPEAT, None))
        with mock.patch("ticket_group.run_jobs", side_effect=subprocess.CalledProcessError(1, "gh")):
            verdict, nightly, groups = build(result(), [], ".", "o/r", "nightly.yaml", "sha", fixes=[])
        self.assertEqual((verdict["verdict"], nightly["latest_run"]["jobs"]), ("quiet", []), "unreadable jobs leave the runner choice to the workflow")
        r = result()
        r["window"][0]["report_found"] = False
        with mock.patch("ticket_group.run_jobs", return_value=jobs) as rj:
            build(r, [], ".", "o/r", "nightly.yaml", "sha", fixes=[])
        rj.assert_called_once_with("o/r", 99)

    def test_the_evidence_runs_install_the_platform_build_of_the_newest_usable_nightly(self):
        """A quiet ticket is checked at main's head, on the Platform build the newest nightly tested, not the default release."""
        jobs = [{"job_id": 1, "name": "Run Ginkgo E2E tests", "conclusion": "success", "url": "https://x/job/1"}]
        with mock.patch("ticket_group.run_jobs", return_value=jobs), \
                mock.patch("ticket_group.download_platform_image", return_value="ghcr.io/loft-sh/vcluster-platform@sha256:abc") as dl:
            _, nightly, _ = build(result(), [], ".", "o/r", "nightly.yaml", "sha", fixes=[])
        dl.assert_called_once_with("o/r", 100)
        self.assertEqual(nightly["latest_run"]["platform_image"], "ghcr.io/loft-sh/vcluster-platform@sha256:abc")
        r = result()
        for w in r["window"]:
            w["report_found"] = False
        with mock.patch("ticket_group.run_jobs", return_value=jobs), mock.patch("ticket_group.download_platform_image") as dl:
            _, nightly, _ = build(r, [], ".", "o/r", "nightly.yaml", "sha", fixes=[])
        dl.assert_not_called()
        self.assertEqual(nightly["latest_run"]["platform_image"], "", "no usable nightly, nothing to pin")
        stderr = io.StringIO()
        with mock.patch("ticket_group.run_jobs", return_value=jobs), contextlib.redirect_stderr(stderr), \
                mock.patch("ticket_group.download_platform_image", side_effect=subprocess.CalledProcessError(1, "gh")):
            _, nightly, _ = build(result(), [], ".", "o/r", "nightly.yaml", "sha", fixes=[])
        self.assertEqual(nightly["latest_run"]["platform_image"], "")
        self.assertIn("::warning::the Platform image of run 100 could not be read", stderr.getvalue())

    def test_the_reruns_of_an_active_ticket_install_the_platform_build_of_the_failing_nightly(self):
        sp = spec(["passed", "failed", "passed", "passed", "passed"])
        run = {"run_id": 99, "url": "https://x/runs/99", "created_at": "2026-11-18T00:00:00Z", "head_sha": "sha1", "conclusion": "failure", "event": "schedule"}
        import collect_nightly
        for cached, expected in (("ghcr.io/loft-sh/vcluster-platform@sha256:def", "ghcr.io/loft-sh/vcluster-platform@sha256:def"), ("", "")):
            with self.subTest(cached=cached), mock.patch.dict(collect_nightly._PLATFORM_IMAGES, {("o/r", 99): cached}), \
                    mock.patch("ticket_group.fetch_run", return_value=dict(run)), mock.patch("ticket_group.run_jobs", return_value=[]), \
                    mock.patch("collect_nightly.download_report", return_value=report()), \
                    mock.patch("ticket_group.download_platform_image") as dl:
                _, nightly, _ = build(result(sp=sp), [], ".", "o/r", "nightly.yaml", "main-sha", fixes=[])
            dl.assert_not_called()
            self.assertEqual(nightly["latest_run"]["platform_image"], expected, "read along with the report, even when it carried none: no second download")

    def test_without_the_platform_build_a_caller_that_pins_it_gets_no_evidence_runs(self):
        """A digest-capable caller must not judge a ticket on the default Platform release: the evidence is unavailable instead."""
        jobs = [{"job_id": 1, "name": "Run Ginkgo E2E tests", "conclusion": "success", "url": "https://x/job/1"}]
        with mock.patch("ticket_group.run_jobs", return_value=jobs), mock.patch("ticket_group.download_platform_image", return_value=""), \
                mock.patch("ticket_group.optional_inputs", return_value=["compose-with-pr", "run-label", "platform-image"]):
            _, _, groups = build(result(), [], ".", "o/r", "nightly.yaml", "sha", fixes=[])
        g = groups["selected"][0]
        self.assertEqual((g["reruns"], g["repeat"], g["rerun_reason"]), (0, 0, ticket_group.NO_PLATFORM_IMAGE))
        with mock.patch("ticket_group.run_jobs", return_value=jobs), mock.patch("ticket_group.download_platform_image", return_value="ghcr.io/x@sha256:1"), \
                mock.patch("ticket_group.optional_inputs", return_value=["compose-with-pr", "run-label", "platform-image"]):
            _, _, groups = build(result(), [], ".", "o/r", "nightly.yaml", "sha", fixes=[])
        self.assertEqual(groups["selected"][0]["reruns"], EVIDENCE_RUNS, "with the digest the evidence runs as before")
        with mock.patch("ticket_group.run_jobs", return_value=jobs), mock.patch("ticket_group.download_platform_image", return_value=""):
            _, _, groups = build(result(), [], ".", "o/r", "nightly.yaml", "sha", fixes=[])
        self.assertEqual(groups["selected"][0]["reruns"], EVIDENCE_RUNS, "a caller whose nightly uses the default release keeps its evidence runs")

    def test_active_build_takes_the_normal_path_from_the_last_failing_nightly(self):
        sp = spec(["passed", "failed", "passed", "passed", "passed"])
        run = {"run_id": 99, "url": "https://x/runs/99", "created_at": "2026-11-18T00:00:00Z", "head_sha": "sha1", "conclusion": "failure", "event": "schedule"}
        with mock.patch("ticket_group.fetch_run", return_value=dict(run)), mock.patch("ticket_group.run_jobs", return_value=[{"job_id": 1, "name": "Run Ginkgo E2E tests", "conclusion": "failure", "url": "https://x/job/1"}]) as rj, \
                mock.patch("collect_nightly.download_report", return_value=report()):
            verdict, nightly, groups = build(result(sp=sp), [], ".", "o/r", "nightly.yaml", "main-sha", fixes=[])
        rj.assert_called_once_with("o/r", 99)
        self.assertEqual((verdict["verdict"], nightly["rerun_marker"]), ("active", "engqa-1"))
        self.assertEqual(nightly["ticket"], {"id": "ENGQA-1", "url": "https://linear.app/loft/issue/ENGQA-1", "title": "Flaky: alpha", "description": ""}, "the fixer learns which ticket it works for")
        latest, failure = nightly["latest_run"], nightly["failures"][0]
        self.assertEqual((latest["run_id"], latest["head_sha"], latest["report_found"], latest["jobs"][0]["name"], latest["counts"]), (99, "sha1", True, "Run Ginkgo E2E tests", {"passed": 1, "failed": 1}))
        self.assertEqual((failure["full_name"], failure["failure_message"], failure["failure_line"], failure["report_entries"][0]["text"], failure["history"], failure["category"]), (NAME, "boom at the thing", 14, "pod list here", ["failed", "passed", "passed", "passed"], "new"))
        self.assertEqual([w["run_id"] for w in nightly["window"]], [99, 98, 97, 96], "the window starts at the failing nightly")
        self.assertEqual([n["full_name"] for n in failure["neighbours"]], ["Alpha does more"])
        g = groups["selected"][0]
        self.assertEqual((g["label"], g["reruns"], g.get("repeat"), g["specs"][0]["full_name"], groups["run"]["run_id"]), ("feature: alpha", 2, None, NAME, 99))

    def test_active_build_without_the_report_still_builds_the_group(self):
        sp = spec(["failed", "passed", "passed", "passed", "passed"])
        run = {"run_id": 100, "url": "https://x/runs/100", "created_at": "2026-11-19T00:00:00Z", "head_sha": "sha0", "conclusion": "failure", "event": "schedule"}
        with mock.patch("ticket_group.fetch_run", return_value=dict(run)), mock.patch("ticket_group.run_jobs", return_value=[]), \
                mock.patch("collect_nightly.download_report", side_effect=subprocess.CalledProcessError(1, "gh")):
            verdict, nightly, groups = build(result(sp=sp), [], ".", "o/r", "nightly.yaml", "main-sha", fixes=[])
        self.assertEqual((nightly["latest_run"]["report_found"], nightly["failures"][0]["state"], nightly["failures"][0]["failure_message"], len(groups["selected"])), (False, "failed", "", 1))
        self.assertEqual(nightly["failures"][0]["container_specs"], [NAME, "Alpha does more"], "the resolved container specs survive a lost report, so the focus keeps the Ordered predecessors")

    def test_active_build_with_a_suite_failure_in_that_nightly_stops_and_says_so(self):
        sp = spec(["failed", "passed", "passed", "passed", "passed"])
        run = {"run_id": 100, "url": "https://x/runs/100", "created_at": "2026-11-19T00:00:00Z", "head_sha": "sha0", "conclusion": "failure", "event": "schedule"}
        broken = report()
        broken[0]["SpecialSuiteFailureReasons"] = ["BeforeSuite failed"]
        with mock.patch("ticket_group.fetch_run", return_value=dict(run)), mock.patch("ticket_group.run_jobs", return_value=[]), \
                mock.patch("collect_nightly.download_report", return_value=broken):
            verdict, nightly, groups = build(result(sp=sp), [], ".", "o/r", "nightly.yaml", "main-sha", fixes=[])
        self.assertEqual((verdict["verdict"], groups["selected"], groups["stop_reason"]), ("active", [], "suite-failure: BeforeSuite failed"))
        self.assertIn("; the pipeline stops there: suite-failure: BeforeSuite failed", verdict["reason"])

    def test_an_active_spec_named_only_in_a_quote_or_another_fix_keeps_its_group(self):
        sp = spec(["failed", "passed", "passed", "passed", "passed"])
        run = {"run_id": 100, "url": "https://x/runs/100", "created_at": "2026-11-19T00:00:00Z", "head_sha": "sha0", "conclusion": "failure", "event": "schedule"}
        prs = [{"number": 5, "url": "https://x/pull/5", "title": "ci: comments", "body": f"After:\n\n> - **Test:** `{NAME}`", "branch": "ci/comments", "author": "someone"},
               {"number": 6, "url": "https://x/pull/6", "title": "ci: report", "body": f"~~~\n`{NAME}` failed\n~~~", "branch": "ci/report", "author": "someone"},
               {"number": 7, "url": "https://x/pull/7", "title": "fix(e2e): beta", "body": f"## Spec\n`Beta does it`\n\n## Verification\n- run 2 failed on `{NAME}`",
                "branch": "flake-fixer/1-beta", "author": "vcluster-qa-bot[bot]"}]
        with mock.patch("ticket_group.fetch_run", return_value=dict(run)), mock.patch("ticket_group.run_jobs", return_value=[]), \
                mock.patch("collect_nightly.download_report", return_value=report()):
            verdict, nightly, groups = build(result(sp=sp), prs, ".", "o/r", "nightly.yaml", "main-sha", fixes=[])
        self.assertEqual((verdict["verdict"], groups["stop_reason"], groups["skipped"]), ("active", "", []))
        self.assertEqual([(g["label"], [s["full_name"] for s in g["specs"]], g["covered"]) for g in groups["selected"]], [("feature: alpha", [NAME], [])],
                         "the verdict and the group read open PRs the same way, so a ticket the verdict calls active reaches the fixer")

    def test_active_spec_already_in_an_open_pr_is_in_flight_before_any_download(self):
        prs = [{"number": 5, "url": "https://x/pull/5", "title": "fix", "body": "`Alpha does the thing`"}]
        with mock.patch("collect_nightly.download_report") as dl:
            verdict, nightly, groups = build(result(sp=spec(["failed", "passed", "passed", "passed", "passed"])), prs, ".", "o/r", "nightly.yaml", "main-sha", fixes=[])
        self.assertEqual((verdict["verdict"], nightly, groups["selected"]), ("in-flight", None, []))
        dl.assert_not_called()


class OutputTest(unittest.TestCase):
    def test_summary_and_outputs(self):
        with mock.patch("ticket_group.run_jobs", return_value=[]):
            verdict, nightly, groups = build(result(), [], ".", "o/r", "nightly.yaml", "main-sha", fixes=[{"number": 7, "url": "https://x/pull/7", "title": "fix", "merged_at": "2026-11-18T12:00:00Z"}])
        with tempfile.TemporaryDirectory() as d:
            write_summary(os.path.join(d, "s.md"), groups, 5)
            write_outputs(os.path.join(d, "out"), groups)
            with open(os.path.join(d, "s.md")) as f:
                text = f.read()
            self.assertIn("- Verdict: **quiet**, no failure in the last 5 nightlies, 5 passes", text)
            self.assertIn("- Earlier fix: [#7](https://x/pull/7) merged 2026-11-18, since then failed 0 and passed 1 nightlies", text)
            self.assertIn(f"- Spec: {NAME} `✓✓✓✓✓` (last 5 nightlies, newest first)", text)
            self.assertIn(f"- Group `feature: alpha`, filter `feature: containsAny alpha`, reruns 2 with {EVIDENCE_REPEAT} extra passes: no failure in the window", text)
            out = outputs_of(os.path.join(d, "out"))
            self.assertEqual((out["verdict"], out["group-count"], out["stop-reason"]), ("quiet", "1", ""))
            self.assertEqual(json.loads(out["groups"])[0]["repeat"], EVIDENCE_REPEAT)

    def test_main_from_files(self):
        with tempfile.TemporaryDirectory() as d:
            p = {k: os.path.join(d, k) for k in ("ticket.json", "prs.json", "fixes.json", "nightly.json", "groups.json", "out", "s.md")}
            with open(p["ticket.json"], "w") as f:
                json.dump(result(), f)
            for k in ("prs.json", "fixes.json"):
                with open(p[k], "w") as f:
                    json.dump([], f)
            stub = os.path.join(d, "gh")
            with open(stub, "w") as f:
                f.write("#!/bin/sh\necho '{\"jobs\":[{\"id\":1,\"name\":\"Run Ginkgo E2E tests\",\"conclusion\":\"success\",\"html_url\":\"https://x/job/1\",\"labels\":[\"large-arm64-8_32-ubuntu2604\"]}]}'\n")
            os.chmod(stub, 0o755)
            res = subprocess.run([sys.executable, SCRIPT, "--repo", "o/r", "--ticket", p["ticket.json"], "--head-sha", "abc", "--root", d, "--open-prs", p["prs.json"], "--merged-fixes", p["fixes.json"],
                                  "--out-nightly", p["nightly.json"], "--out-groups", p["groups.json"], "--github-output", p["out"], "--summary", p["s.md"]],
                                 capture_output=True, text=True, env={**os.environ, "PATH": d + os.pathsep + os.environ["PATH"]})
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("ENGQA-1 is quiet, 1 group(s)", res.stderr)
            with open(p["groups.json"]) as f:
                groups = json.load(f)
            with open(p["nightly.json"]) as f:
                nightly = json.load(f)
            self.assertEqual((groups["verdict"]["verdict"], groups["ticket"]["id"], nightly["latest_run"]["head_sha"], nightly["rerun_marker"]), ("quiet", "ENGQA-1", "abc", "engqa-1"))
            self.assertEqual(nightly["latest_run"]["jobs"][0]["labels"], ["large-arm64-8_32-ubuntu2604"], "the newest nightly's runner travels with the stand-in nightly")
            self.assertEqual(outputs_of(p["out"])["verdict"], "quiet")

    def test_main_without_a_group_writes_no_nightly(self):
        with tempfile.TemporaryDirectory() as d:
            p = {k: os.path.join(d, k) for k in ("ticket.json", "prs.json", "nightly.json", "groups.json", "out")}
            with open(p["ticket.json"], "w") as f:
                json.dump(result("none"), f)
            with open(p["prs.json"], "w") as f:
                json.dump([], f)
            res = subprocess.run([sys.executable, SCRIPT, "--ticket", p["ticket.json"], "--head-sha", "abc", "--open-prs", p["prs.json"], "--out-nightly", p["nightly.json"], "--out-groups", p["groups.json"], "--github-output", p["out"]], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse(os.path.exists(p["nightly.json"]))
            self.assertEqual((outputs_of(p["out"])["verdict"], outputs_of(p["out"])["group-count"]), ("not-found", "0"))


if __name__ == "__main__":
    unittest.main()
