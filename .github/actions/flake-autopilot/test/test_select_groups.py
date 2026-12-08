import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import select_groups  # noqa: E402
from select_groups import ginkgo_filter, group_label, names_spec, rerun_plan, select, write_outputs, write_summary  # noqa: E402


def outputs_of(path):
    """GITHUB_OUTPUT in the heredoc form the scripts write: name<<MARK ... MARK."""
    values, lines = {}, open(path).read().splitlines()
    i = 0
    while i < len(lines):
        name, marker = lines[i].split("<<", 1)
        end = lines.index(marker, i + 1)
        values[name] = "\n".join(lines[i + 1:end])
        i = end + 1
    return values

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "select_groups.py")


def failure(name, labels, category="new", history=None, message="boom"):
    return {
        "full_name": name, "leaf": name.split(" ")[-1], "containers": name.split(" ")[:-1], "container_specs": [name], "suite": "vCluster Platform E2E Suite", "labels": labels, "file": "e2e/x.go", "line": 1,
        "failure_file": "e2e/x.go", "failure_line": 2, "failure_message": message, "state": "failed",
        "num_attempts": 1, "parallel_process": 1, "category": category,
        "history": history or ["failed", "passed"], "streak": 1, "fails_in_window": 1,
        "passes_in_window": 1, "last_pass_before_streak": None,
        "neighbours": [{"full_name": "N one", "state": "passed", "overlap_seconds": 3.0}],
    }


def nightly(*failures, reasons=None):
    return {
        "latest_run": {"run_id": 1, "url": "https://x/runs/1", "head_sha": "abc",
                       "special_failure_reasons": reasons or []},
        "failures": list(failures),
    }


class AgentSpecTest(unittest.TestCase):
    def test_the_group_carries_no_report_entries_since_it_travels_as_one_env_string(self):
        from select_groups import spec_for_agent
        spec = spec_for_agent(dict(failure("S x", ["a"]), report_entries=[{"name": "logs", "text": "x" * 70000}]))
        self.assertNotIn("report_entries", spec, "Linux caps one env or argv string at 128 KB; agent_input reads them from nightly.json")


class GroupLabelTest(unittest.TestCase):
    def test_feature_label_wins_over_other_keyed_labels(self):
        self.assertEqual(group_label(["pr", "managementv1: virtual-cluster-instance", "feature: forward-token"]), "feature: forward-token")

    def test_keyed_label_wins_over_bare_label(self):
        self.assertEqual(group_label(["node-provider: metal3", "auto-nodes", "pr"]), "node-provider: metal3")

    def test_bare_feature_label_when_nothing_else(self):
        self.assertEqual(group_label(["core", "node-profiles", "nightly"]), "node-profiles")

    def test_environment_and_tier_labels_never_group(self):
        self.assertEqual(group_label(["hyperscaler: aws", "nightly", "feature: audit-iam"]), "feature: audit-iam")
        self.assertEqual(group_label(["hyperscaler: aws", "nightly", "core"]), "unlabeled")

    def test_a_repository_adds_its_own_environment_labels_to_the_ignored_ones(self):
        pro = ["cluster: vcluster-pro-e2e", "db-datasource", "snapshots", "pr"]
        self.assertEqual(group_label(pro), "cluster: vcluster-pro-e2e", "as before: a keyed label beats a bare one")
        with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_IGNORED_LABEL_PREFIXES": "cluster:, controlplanetenancy:", "FLAKE_AUTOPILOT_IGNORED_LABELS": "Serial"}, clear=False):
            self.assertEqual(group_label(pro), "db-datasource", "the repository's environment family is ignored, so the feature label groups")
            self.assertEqual(group_label(["Serial", "cluster: vcluster-pro-e2e", "controlplanetenancy: standalone", "pr"]), "unlabeled")
            self.assertEqual(group_label(["hyperscaler: aws", "nightly", "core"]), "unlabeled", "the built-in ones still count")

    def test_among_several_labels_of_a_kind_the_one_the_spec_names_wins(self):
        labels = ["integration: argocd", "integration: fleet-observability", "nightly"]
        self.assertEqual(group_label(labels, "Fleet Observability Grafana Integration bounds a tenant's metrics queries", "e2e/test_integrations/test_fleet_observability.go"),
                         "integration: fleet-observability")
        self.assertEqual(group_label(labels, "Argo CD Project syncs an app", "e2e/test_integrations/test_argocd.go"), "integration: argocd")
        self.assertEqual(group_label(labels), "integration: argocd", "nothing to go by: the first in order")
        self.assertEqual(group_label(["feature: kubectl-shell", "feature: db-connector"], "DB Connector with Azure", "e2e/test_features/db_connector/db_connector.go"), "feature: db-connector")
        self.assertEqual(group_label(["feature: connector", "feature: db-connector"], "DB Connector with Azure", "e2e/test_features/db_connector/db_connector.go"), "feature: db-connector",
                         "the longest match is the most specific one")

    def test_filter_syntax_matches_the_pr_template(self):
        self.assertEqual(ginkgo_filter("feature: db-connector"), "feature: containsAny db-connector")
        self.assertEqual(ginkgo_filter("auto-nodes"), "auto-nodes")
        self.assertEqual(ginkgo_filter("unlabeled"), "")


class OpenPrsTest(unittest.TestCase):
    def test_every_page_of_open_prs_is_read(self):
        pages = {1: [{"number": n, "html_url": f"https://x/pull/{n}", "title": "t", "body": None} for n in range(100)],
                 2: [{"number": 100, "html_url": "https://x/pull/100", "title": "t", "body": "Spec: `A one`", "head": {"ref": "flake-fixer/1-a"}, "user": {"login": "vcluster-qa-bot[bot]"}}]}
        asked = []

        def fake_api(path):
            asked.append(path)
            return pages[int(path.rsplit("page=", 1)[1])]

        with mock.patch.object(select_groups, "gh_api", fake_api):
            prs = select_groups.open_prs("loft-sh/loft-enterprise")
        self.assertEqual(len(prs), 101)
        self.assertEqual((prs[0]["body"], prs[-1]["body"]), ("", "Spec: `A one`"))
        self.assertEqual((prs[0]["branch"], prs[0]["author"], prs[-1]["branch"], prs[-1]["author"]), ("", "", "flake-fixer/1-a", "vcluster-qa-bot[bot]"),
                         "the ticket answer tells the bot's own fix PR by its branch and author")
        self.assertEqual(asked, ["repos/loft-sh/loft-enterprise/pulls?state=open&per_page=100&page=1",
                                 "repos/loft-sh/loft-enterprise/pulls?state=open&per_page=100&page=2"])


class RerunPlanTest(unittest.TestCase):
    def test_history_decides_how_many_reruns(self):
        self.assertEqual(rerun_plan([failure("a", [], "flaky", ["failed", "passed", "failed", "passed"])])[0], 0)
        self.assertEqual(rerun_plan([failure("a", [], "broken", ["failed", "failed", "failed", "passed"])])[0], 2)
        self.assertEqual(rerun_plan([failure("a", [], "new", ["failed", "passed", "passed", "passed"])])[0], 2)

    def test_thin_history_counts_as_new(self):
        self.assertEqual(rerun_plan([failure("a", [], "broken", ["failed", "absent", "no-report"])])[0], 2)
        self.assertEqual(rerun_plan([failure("a", [], "broken", ["failed", "skipped", "skipped", "pending"])])[0], 2,
                         "skipped and pending runs are not evidence either")

    def test_group_takes_the_largest_need(self):
        n, why = rerun_plan([failure("a", [], "flaky", ["failed", "passed", "failed", "passed"]),
                             failure("b", [], "new", ["failed", "passed", "passed", "passed"])])
        self.assertEqual(n, 2)
        self.assertIn("no evidence yet", why)

    def test_selected_groups_carry_the_plan(self):
        got = select(nightly(failure("A one", ["feature: a"], "new", ["failed", "passed", "passed", "passed"])), [], 3, 5)
        self.assertEqual(got["selected"][0]["reruns"], 2)
        self.assertIn("no evidence yet", got["selected"][0]["rerun_reason"])

    def test_an_unlabeled_group_has_no_filter_and_no_reruns(self):
        got = select(nightly(failure("Bare one", ["core", "managementv1", "pr"])), [], 3, 5)
        g = got["selected"][0]
        self.assertEqual((g["label"], g["filter"], g["reruns"]), ("unlabeled", "", 0))
        self.assertIn("no label filter", g["rerun_reason"])


class SelectTest(unittest.TestCase):
    def test_groups_by_label_orders_by_size_and_caps(self):
        data = nightly(
            failure("A one", ["feature: a"]), failure("A two", ["feature: a"]),
            failure("B one", ["feature: b"]), failure("C one", ["feature: c"]), failure("D one", ["feature: d"]),
        )
        got = select(data, [], max_groups=3, max_specs=5)
        self.assertEqual(got["stop_reason"], "")
        self.assertEqual([g["label"] for g in got["selected"]], ["feature: a", "feature: b", "feature: c"])
        self.assertEqual(len(got["selected"][0]["specs"]), 2)
        self.assertEqual([(g["label"], g["skipped"]) for g in got["skipped"]], [("feature: d", "cap reached")])

    def test_a_release_run_gets_one_group_per_spec_so_every_spec_has_its_own_answer(self):
        data = nightly(failure("A one", ["feature: a"]), failure("A two", ["feature: a"]), failure("B one", ["feature: b"]),
                       failure("C one", ["feature: c"]), failure("D one", ["feature: d"]), failure("E one", ["feature: e"]))
        data["latest_run"]["release"] = {"ref": "v5.0.0-rc.7", "branch": "release-5.0"}
        prs = [{"number": 7, "url": "https://x/pull/7", "title": "docs: mention the flaky spec", "body": "## Spec\n\n`B one`\n"},
               {"number": 8, "url": "https://x/pull/8", "title": "test(e2e): fix B one", "body": "Fixes `B one`"}]
        got = select(data, prs, max_groups=2, max_specs=8)
        self.assertEqual([(g["label"], g["spec"], [s["full_name"] for s in g["specs"]]) for g in got["selected"]],
                         [("feature: a", "A one", ["A one"]), ("feature: a", "A two", ["A two"]), ("feature: b", "B one", ["B one"]), ("feature: c", "C one", ["C one"]),
                          ("feature: d", "D one", ["D one"]), ("feature: e", "E one", ["E one"])],
                         "ENGQA-2132 asks for a class and a fix or issue per failed spec; one answer per feature hid the second spec, "
                         "and the group cap does not cut a release run short of the spec cap")
        self.assertEqual({(g["reruns"], g["rerun_reason"]) for g in got["selected"]}, {(0, "a release run gets no reruns")})
        self.assertEqual((got["skipped"], [g["covered"] for g in got["selected"]]), ([], [[]] * 6),
                         "an open PR that names the spec may be about another failure, so a release run still triages the spec")
        named = got["selected"][2]["specs"][0]
        self.assertEqual(named["open_prs"], [{"number": 7, "url": "https://x/pull/7", "title": "docs: mention the flaky spec"},
                                             {"number": 8, "url": "https://x/pull/8", "title": "test(e2e): fix B one"}], "the fixer gets them as context and links the one that fits")
        self.assertNotIn("open_prs", got["selected"][0]["specs"][0])
        many = [{"number": n, "url": f"https://x/pull/{n}", "title": "t", "body": "`A one`"} for n in range(1, 9)]
        self.assertEqual(len(select(data, many, max_groups=2, max_specs=8)["selected"][0]["specs"][0]["open_prs"]), 5)
        self.assertEqual(select(data, [], max_groups=2, max_specs=5)["stop_reason"], "too-many-failures: 6 specs failed, limit 5")
        del data["latest_run"]["release"]
        on_main = select(data, prs, max_groups=5, max_specs=8)
        self.assertEqual([(g["label"], len(g["specs"]), "spec" in g) for g in on_main["selected"]][0], ("feature: a", 2, False), "a run on main still groups by feature")
        self.assertEqual([(g["label"], g["skipped"]) for g in on_main["skipped"]], [("feature: b", "open PR #7")], "and still leaves a spec with an open PR to that PR")
        self.assertFalse(any("open_prs" in s for g in on_main["selected"] for s in g["specs"]))

    def test_a_pr_names_a_spec_only_as_a_whole_name(self):
        self.assertTrue(names_spec("Fixes `X should create the cluster` in the nightly", "X should create the cluster"))
        self.assertTrue(names_spec("Spec: X should create the cluster\nRun: 1", "X should create the cluster"))
        self.assertTrue(names_spec("Fixes X should create the cluster.", "X should create the cluster"))
        self.assertFalse(names_spec("Fixes X should create the cluster with a proxy", "X should create the cluster"))
        self.assertFalse(names_spec("Fixes X should create the cluster, with a proxy", "X should create the cluster"), "punctuation ends the name only at the end of a line")
        self.assertFalse(names_spec("Fixes AX should create the cluster", "X should create the cluster"))
        self.assertTrue(names_spec("Spec: X should create the cluster\r\nRun: 1", "X should create the cluster"), "a body written in the web UI has CRLF")

    def test_the_bot_pr_body_shape_is_found_and_a_name_run_into_its_location_is_not(self):
        body = ("Opened by the flake fixer bot after nightly run [1](https://x/runs/1). Draft until a person reviews it.\n\n"
                "## Spec\n\n`X should create the cluster`\n\ne2e/x.go:12, failed 3 of the last 14 nightlies\n\n## Root cause\n")
        self.assertTrue(names_spec(body, "X should create the cluster"), "the template puts the full name in backticks on its own line")
        self.assertFalse(names_spec("## Spec\n\nX should create the cluster (e2e/x.go:12), failed 3 of 14\n", "X should create the cluster"),
                         "a name run into its location is not a whole name, so the template must not write it that way")

    def test_only_the_covered_spec_leaves_the_group(self):
        data = nightly(failure("A one", ["feature: a"]), failure("A two", ["feature: a"]))
        prs = [{"number": 42, "url": "https://x/pull/42", "title": "fix", "body": "Fixes `A one`"}]
        got = select(data, prs, max_groups=3, max_specs=5)
        self.assertEqual([s["full_name"] for s in got["selected"][0]["specs"]], ["A two"])
        self.assertEqual(got["selected"][0]["covered"], [{"full_name": "A one", "pr": 42, "pr_url": "https://x/pull/42"}])
        self.assertEqual(got["skipped"], [])

    def test_any_open_pr_naming_a_spec_skips_its_group_and_frees_a_slot(self):
        data = nightly(
            failure("A one", ["feature: a"]), failure("B one", ["feature: b"]),
            failure("C one", ["feature: c"]), failure("D one", ["feature: d"]),
        )
        prs = [{"number": 42, "url": "https://x/pull/42", "title": "fix", "body": "Spec: `A one` failed"}]
        got = select(data, prs, max_groups=3, max_specs=5)
        self.assertEqual([g["label"] for g in got["selected"]], ["feature: b", "feature: c", "feature: d"])
        self.assertEqual(got["skipped"][0]["label"], "feature: a")
        self.assertEqual(got["skipped"][0]["skipped"], "open PR #42")
        self.assertEqual(got["skipped"][0]["pr_url"], "https://x/pull/42")

    def test_a_bot_pr_covers_only_the_spec_its_own_section_names(self):
        data = nightly(failure("A one", ["feature: a"]), failure("B one", ["feature: b"]))
        verification = ("## Spec\n`A one`\n`e2e/a.go:1`\n\n## Root cause\nx\n\n## Verification\n"
                        "- Run 3 failed on `B one`, specs this PR does not touch\n")
        prs = [{"number": 42, "url": "https://x/pull/42", "title": "fix", "body": verification, "branch": "flake-fixer/1-a", "author": "vcluster-qa-bot[bot]"}]
        got = select(data, prs, max_groups=3, max_specs=5)
        self.assertEqual([g["label"] for g in got["selected"]], ["feature: b"], "B one failed in #42's feature runs; #42 is not its fix")
        self.assertEqual(got["skipped"][0]["skipped"], "open PR #42")
        self.assertEqual(select_groups.own_spec_text("Fixes `A one` by hand"), "Fixes `A one` by hand", "a person's PR without the section: the whole body")
        for why, by in (("a person's PR", {"branch": "fix/a", "author": "someone"}), ("the bot's PR on another branch", {"branch": "fix/a", "author": "vcluster-qa-bot[bot]"}),
                        ("a PR on the bot's branch prefix by a person", {"branch": "flake-fixer/1-a", "author": "someone"})):
            got = select(data, [dict(prs[0], **by)], max_groups=3, max_specs=5)
            self.assertEqual((got["selected"], len(got["skipped"])), ([], 2), f"{why} with a Spec heading: its whole body counts, only the fixer's own section is narrowed")

    def test_a_spec_named_only_in_a_quote_or_a_code_block_stays_in_its_group(self):
        data = nightly(failure("A one", ["feature: a"]))
        for body in ("> Fixes `A one`", "```\n`A one` failed\n```", "~~~\n`A one` failed\n~~~", "  ~~~~ log\n`A one`\n  ~~~~", "```\n## Spec\n`A one`\n```",
                     "````\n```\nend of a fence inside\n```\n`A one`\n````", "~~~\n```\n`A one`\n~~~", "```\n```go\n`A one`\n```", "Log:\n```\n`A one` failed",
                     "- ~~~\n  `A one` failed\n  ~~~", "2) ```\n   `A one`\n   ```", "- > Fixes `A one`", "- log:\n\n  ```\n  x\n```\n`A one`",
                     "- a\n  - b\n\n    ```\n    `A one`\n\n    ```", "- item\n\ntext\n  ```\n`A one`\n  ```", "- item\n```\n`A one`\n```",
                     "- - -\n  ~~~text\n`A one`\n~~~", " 1.\n   ```\n`A one`\n```", "~~~\n    ~~~\n`A one`\n~~~", "> a quote\n`A one`", "    `A one`",
                     "<!--\n`A one`\n-->", "Adds a step. <!-- `A one` -->", "Adds <!-- a\n`A one`\n-->"):
            got = select(data, [{"number": 42, "url": "https://x/pull/42", "title": "ci", "body": body}], max_groups=3, max_specs=5)
            self.assertEqual(([g["label"] for g in got["selected"]], got["skipped"]), (["feature: a"], []), f"{body!r} is an example, not the PR's own words")
        for body in ("```x``` is inline code.\nFixes `A one`", "```\nlog\n```\nFixes `A one`", "~~~\nlog\n~~~ \nFixes `A one`", "```\nlog\n``` \nFixes `A one`",
                     "- Log:\n\n  ```text\n  runner exited\n\nFixes `A one`", "- a\n  - b\n\n    ```\n    log\n  Fixes `A one`",
                     "- Log:\n  ```\n  x\n  ```\n- Fixes `A one`", "    ```\nFixes `A one`", "<!--\n```\n-->\nFixes `A one`",
                     "Fixes `A one` <!-- see the run -->", "Adds <!-- a\n\n`A one` -->"):
            got = select(data, [{"number": 42, "url": "https://x/pull/42", "title": "ci", "body": body}], max_groups=3, max_specs=5)
            self.assertEqual(got["skipped"][0]["skipped"], "open PR #42", f"{body!r}: the name is outside the code block")
        fixer = {"number": 42, "url": "https://x/pull/42", "title": "fix", "branch": "flake-fixer/1-b", "author": "vcluster-qa-bot[bot]",
                 "body": "An example:\n```\n## Spec\n`A one`\n```\n\n## Spec\n`B one`\n"}
        got = select(data, [fixer], max_groups=3, max_specs=5)
        self.assertEqual(([g["label"] for g in got["selected"]], got["skipped"]), (["feature: a"], []), "a Spec heading inside a fence is not the fixer PR's own section")

    def test_too_many_failures_stops(self):
        data = nightly(*[failure(f"S{i}", ["feature: a"]) for i in range(6)])
        got = select(data, [], max_groups=3, max_specs=5)
        self.assertTrue(got["stop_reason"].startswith("too-many-failures: 6 specs failed"))
        self.assertEqual(got["selected"], [])

    def test_defaults_allow_eight_specs_and_five_groups(self):
        data = nightly(*[failure(f"S{i}", [f"feature: f{i}"]) for i in range(8)])
        with tempfile.TemporaryDirectory() as d:
            inp, out, prs = os.path.join(d, "n.json"), os.path.join(d, "g.json"), os.path.join(d, "p.json")
            with open(inp, "w") as f:
                json.dump(data, f)
            with open(prs, "w") as f:
                json.dump([], f)
            subprocess.run([sys.executable, SCRIPT, "--nightly", inp, "--out", out, "--open-prs", prs], check=True, capture_output=True)
            with open(out) as f:
                got = json.load(f)
        self.assertEqual(got["stop_reason"], "")
        self.assertEqual(len(got["selected"]), 5)
        self.assertEqual([g["skipped"] for g in got["skipped"]], ["cap reached"] * 3)

    def test_suite_level_failure_stops(self):
        data = nightly(failure("S", ["feature: a"]), reasons=["BeforeSuite failed"])
        got = select(data, [], 3, 5)
        self.assertEqual(got["stop_reason"], "suite-failure: BeforeSuite failed")

    def test_suites_ginkgo_never_ran_do_not_stop_and_are_named_in_the_summary(self):
        data = nightly(failure("S", ["feature: a"]))
        data["latest_run"]["suites_not_run"] = ["e2e/calico", "e2e/customer", "e2e/selinux"]
        got = select(data, [], 3, 5)
        self.assertEqual(got["stop_reason"], "")
        self.assertEqual(len(got["selected"]), 1)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "summary.md")
            write_summary(path, got)
            with open(path) as f:
                self.assertIn("- Suites not run: e2e/calico, e2e/customer, e2e/selinux (Ginkgo stopped after the first failing suite", f.read())

    def test_nothing_failed_stops(self):
        got = select(nightly(), [], 3, 5)
        self.assertEqual(got["stop_reason"], "no-failures")

    def test_long_failure_messages_are_truncated_for_the_agent(self):
        data = nightly(failure("S", ["feature: a"], message="x" * 5000))
        got = select(data, [], 3, 5)
        msg = got["selected"][0]["specs"][0]["failure_message"]
        self.assertTrue(msg.endswith("[truncated]"))
        self.assertLess(len(msg), 2100)

    def test_outputs_and_summary(self):
        data = nightly(failure("A one", ["feature: a"], "flaky", ["failed", "passed", "failed"]))
        got = select(data, [], 3, 5)
        with tempfile.TemporaryDirectory() as d:
            out, summary = os.path.join(d, "out"), os.path.join(d, "summary")
            write_outputs(out, got)
            write_summary(summary, got)
            outputs = outputs_of(out)
            self.assertEqual(outputs["group-count"], "1")
            self.assertEqual(outputs["stop-reason"], "")
            groups = json.loads(outputs["groups"])
            self.assertEqual(groups[0]["filter"], "feature: containsAny a")
            self.assertEqual(groups[0]["specs"][0]["leaf"], "one")
            self.assertEqual(groups[0]["specs"][0]["containers"], ["A"])
            self.assertEqual(groups[0]["specs"][0]["suite"], "vCluster Platform E2E Suite", "the rerun focus needs it")
            self.assertEqual(groups[0]["specs"][0]["neighbours"][0]["full_name"], "N one")
            with open(summary) as f:
                text = f.read()
            self.assertIn("| `feature: a` | A one | flaky | `✗✓✗` |", text)
            self.assertIn("· no data", text, "the marks get a legend")


if __name__ == "__main__":
    unittest.main()
