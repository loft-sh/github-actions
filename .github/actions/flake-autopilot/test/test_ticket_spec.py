import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import ticket_spec  # noqa: E402
from ticket_spec import candidates, catalog_of, expand, norm, read_ticket, resolve, write_outputs, write_summary  # noqa: E402
from test_select_groups import outputs_of  # noqa: E402

SCRIPT = os.path.join(os.path.dirname(__file__), "..", "scripts", "ticket_spec.py")
AGENTLESS = "virtualclusterinstances.management.loft.sh/v1 Access Agentless Virtual Cluster Instance access via platform works"
A11 = "Standalone Snapshot Connected Platform managed standalone with agent survives snapshot/restore"
A12 = "Standalone Snapshot Connected Platform API-key standalone (no agent) survives snapshot/restore"
METRICS = "per-instance metrics gating via management SelfSubjectAccessReview allows the member once added to the instance spec.access"
METRICS_DENY = "per-instance metrics gating via management SelfSubjectAccessReview denies a stranger"
VAULT_INLINE = "Vault Integration SharedSecrets with token_inline authentication should sync from Vault secrets with kv1 engine"
VAULT_SECRET = "Vault Integration SharedSecrets with token_secret authentication should sync from Vault secrets with kv1 engine"
SLEEP = "Virtual Cluster Instance sleep mode Creates a virtual cluster instance and validates sleep and wakeup functionality"
RENAMED = "Old Spec that was renamed last week"
SHORT = "Short spec name"
TINY = "ab cd ef gh"
SNAPSHOT_FILE = "e2e/test_features/standalone/snapshot_connected_platform.go"
METRICS_FILE = "e2e/test_storage_v1/test_access_key_metrics_scope.go"


def run(i):
    return {"run_id": 100 - i, "created_at": f"2026-11-{19 - i:02d}T00:00:00Z", "head_sha": f"sha{i}", "url": f"https://x/runs/{100 - i}", "report_found": True}


def spec(file, line, history=("passed", "passed", "passed"), labels=("core",), containers=None, suite="vCluster Platform E2E Suite"):
    return {"file": file, "line": line, "labels": list(labels), "containers": containers or [file], "leaf": "", "suite": suite, "history": list(history)}


CATALOG = {
    "window": [run(0), run(1), run(2)],
    "specs": {
        AGENTLESS: spec("e2e/test_management_v1/test_virtual_cluster_instance_agentless.go", 120),
        A11: spec(SNAPSHOT_FILE, 60, ("failed", "passed", "passed")),
        A12: spec(SNAPSHOT_FILE, 180),
        METRICS: spec(METRICS_FILE, 530),
        METRICS_DENY: spec(METRICS_FILE, 500),
        VAULT_INLINE: spec("e2e/test_integrations/test_vault.go", 690, containers=["Vault Integration", "SharedSecrets with token_inline authentication"]),
        VAULT_SECRET: spec("e2e/test_integrations/test_vault.go", 690, containers=["Vault Integration", "SharedSecrets with token_secret authentication"]),
        SLEEP: spec("e2e/test_virtualclusterinstance_2/virtualclusterinstance/sleepmode.go", 91),
        RENAMED: spec("e2e/old.go", 10, ("absent", "passed", "passed")),
        SHORT: spec("e2e/short.go", 5),
        "Virtual Cluster Instance sleep mode wakes up on request": spec("e2e/test_virtualclusterinstance_2/virtualclusterinstance/sleepmode.go", 200),
        TINY: spec("e2e/tiny.go", 5),
        "Vault Integration SharedSecrets with token_inline authentication should list the secrets": spec("e2e/test_integrations/test_vault.go", 720, containers=["Vault Integration", "SharedSecrets with token_inline authentication"]),
    },
}


def ticket(description, title="Flaky: something"):
    return {"id": "ENGQA-1", "title": title, "description": description, "url": "https://linear.app/loft/issue/ENGQA-1", "state": {"name": "Backlog", "type": "backlog"}}


class CandidatesTest(unittest.TestCase):
    def test_spec_line_phrases_come_first_and_drop_the_label_list(self):
        c = candidates(ticket("## Summary\n\nFlaky failure in `e2e/test_features/standalone/snapshot_connected_platform.go`.\n\n* Spec: `Standalone Snapshot Connected Platform > survives snapshot/restore` `[standalone, pr]`\n* **A11** — `managed standalone with agent` (Platform agent deployed)"))
        self.assertEqual(c[0], {"text": "Standalone Snapshot Connected Platform > survives snapshot/restore", "kind": "spec-line"})
        self.assertNotIn("[standalone, pr]", [x["text"] for x in c])
        self.assertIn({"text": "managed standalone with agent", "kind": "text"}, c)
        self.assertIn({"text": SNAPSHOT_FILE, "kind": "file", "line": None}, c)

    def test_heading_then_next_line_counts_as_the_spec_line(self):
        c = candidates(ticket("## Failing test\n\n* `Access Agentless Virtual Cluster Instance access via platform works`\n\n## Why\n\n* `kubectl get pods` shows nothing"))
        self.assertEqual(c[0], {"text": "Access Agentless Virtual Cluster Instance access via platform works", "kind": "spec-line"})
        self.assertEqual([x["kind"] for x in c if x["text"] == "kubectl get pods"], ["text"], "a later phrase is a plain text candidate")

    def test_arrow_joined_phrases_form_one_candidate_and_the_file_keeps_its_line(self):
        c = candidates(ticket("## Symptom\n\nSpec `per-instance metrics gating via management SelfSubjectAccessReview` → `[It] allows the member once added to the instance spec.access` (labels `core, pr, storagev1: access-key`) fails at `e2e/test_storage_v1/test_access_key_metrics_scope.go:544`:"))
        self.assertEqual(c[0], {"text": "per-instance metrics gating via management SelfSubjectAccessReview [It] allows the member once added to the instance spec.access", "kind": "spec-line"})
        self.assertIn({"text": METRICS_FILE, "kind": "file", "line": 544}, c)
        self.assertNotIn("core, pr, storagev1: access-key", [x["text"] for x in c], "a two-word phrase is no spec name")

    def test_title_quote_code_lines_and_runner_paths(self):
        desc = "Cleanup fails:\n\n```\n• [FAILED] [90.186 seconds]\nVirtual Cluster Instance sleep mode [It] Creates a virtual cluster instance and validates sleep and wakeup functionality\n/home/runner/work/loft-enterprise/loft-enterprise/e2e/test_virtualclusterinstance_2/virtualclusterinstance/sleepmode.go:91\n  github.com/onsi/gomega/internal.(*AsyncAssertion).match(0xc0003a6cb0)\n    vendor/github.com/onsi/gomega/internal/async_assertion.go:558\n```\n"
        c = candidates(ticket(desc, title='Flaky: "Access Agentless Virtual Cluster Instance access via platform works" nightly failure'))
        self.assertIn({"text": "Access Agentless Virtual Cluster Instance access via platform works", "kind": "title"}, c)
        self.assertIn({"text": "Virtual Cluster Instance sleep mode Creates a virtual cluster instance and validates sleep and wakeup functionality", "kind": "code-line"}, c)
        files = [x for x in c if x["kind"] == "file"]
        self.assertEqual(files, [{"text": "e2e/test_virtualclusterinstance_2/virtualclusterinstance/sleepmode.go", "kind": "file", "line": 91}], "the runner prefix goes, vendor paths never count")

    def test_code_lines_keep_a_slash_inside_a_spec_name_but_not_a_path(self):
        desc = "```\nvirtualclusterinstances.management.loft.sh/v1 Access Agentless Virtual Cluster Instance [It] access via platform works\nStandalone Snapshot Connected Platform survives snapshot/restore after a while\nAPI GET /healthz returns ok with details\nProxy forwards / to the platform login page\n  /home/runner/work/loft-enterprise/loft-enterprise/e2e/test_management_v1/test_vci.go:135 some words here\n  /home/runner/work/other some words here\n  In [It] at: e2e/test_management_v1/test_vci.go:140 some words here\n  github.com/onsi/ginkgo/v2/internal.extractBodyFunction.func3 some words here\n  vendor/github.com/onsi/gomega/internal/async_assertion.go:558 and more words\n  ../relative/thing.go:1 and more words\n```"
        lines = [c["text"] for c in candidates(ticket(desc)) if c["kind"] == "code-line"]
        self.assertEqual(lines, [AGENTLESS, "Standalone Snapshot Connected Platform survives snapshot/restore after a while", "API GET /healthz returns ok with details", "Proxy forwards / to the platform login page"])

    def test_a_code_line_loses_its_label_list(self):
        desc = "```\nSummarizing 1 Failure:\n  [FAIL] Virtual Cluster Instance sleep mode [It] Creates a virtual cluster instance and validates sleep and wakeup functionality [sleep-mode, pr]\n  /home/runner/work/loft-enterprise/loft-enterprise/e2e/helper/wait.go:88\n```"
        r = resolve(ticket(desc), CATALOG)
        self.assertEqual((r["status"], r["matched_by"], r["spec"]["full_name"]), ("one", "code-line", SLEEP))

    def test_the_title_counts_in_backticks_quotes_or_bare(self):
        self.assertIn({"text": "Access Agentless Virtual Cluster Instance access via platform works", "kind": "title"}, candidates(ticket("", title="Flaky: `Access Agentless Virtual Cluster Instance access via platform works` on nightly")))
        bare = candidates(ticket("", title="[Flaky Test] Access Agentless Virtual Cluster Instance access via platform works — vpn peer never registers"))
        self.assertEqual([c for c in bare if c["kind"] == "bare-title"], [{"text": "Access Agentless Virtual Cluster Instance access via platform works", "kind": "bare-title"}])
        r = resolve(ticket("", title="Flaky: Access Agentless Virtual Cluster Instance access via platform works"), CATALOG)
        self.assertEqual((r["status"], r["matched_by"]), ("one", "bare-title"))
        self.assertEqual([c for c in candidates(ticket("", title="Improve the project tests")) if c["kind"] == "bare-title"], [{"text": "Improve the project tests", "kind": "bare-title"}])
        self.assertEqual([c for c in candidates(ticket("", title="Flaky: SSO login")) if c["kind"] == "bare-title"], [], "two words are not a spec name")
        colon = candidates(ticket("", title="Flaky: teams.management.loft.sh/v1 subresource: permissions project membership returns project owner membership"))
        self.assertEqual([c["text"] for c in colon if c["kind"] == "bare-title"], ["teams.management.loft.sh/v1 subresource: permissions project membership returns project owner membership"], "a colon inside the name does not cut it")

    def test_a_bare_title_never_outranks_an_exact_code_line(self):
        desc = "```\n[FAIL] Virtual Cluster Instance sleep mode [It] Creates a virtual cluster instance and validates sleep and wakeup functionality\n```"
        r = resolve(ticket(desc, title="Flaky: Virtual Cluster Instance sleep mode"), CATALOG)
        self.assertEqual((r["status"], r["matched_by"], r["spec"]["full_name"]), ("one", "code-line", SLEEP))
        r = resolve(ticket("", title="Flaky: Virtual Cluster Instance sleep mode"), CATALOG)
        self.assertEqual((r["status"], r["matched_by"], r["match_count"]), ("many", "bare-title", 2), "with nothing better the bare title still narrows the list")

    def test_a_file_then_the_same_file_with_a_line_is_one_candidate(self):
        c = candidates(ticket("In `e2e/test_storage_v1/test_access_key_metrics_scope.go`, at `e2e/test_storage_v1/test_access_key_metrics_scope.go:544`"))
        self.assertEqual([x for x in c if x["kind"] == "file"], [{"text": METRICS_FILE, "kind": "file", "line": 544}])

    def test_a_file_under_another_test_root_or_a_reported_path_is_the_file_the_catalog_has(self):
        staged = "staging/github.com/loft-sh/vcluster/e2e/test_coredns/coredns.go"
        reported = "vendor/github.com/loft-sh/vcluster/e2e/test_coredns/coredns.go"
        runner = f"/home/runner/work{ticket_spec.RUNNER_PATH_MARKER}{reported}"
        desc = f"Fails in `{reported}:42` (the tree is {staged}; the report says {runner}:42)"
        self.assertEqual([x for x in candidates(ticket(desc)) if x["kind"] == "file"], [],
                         "with the loft-enterprise defaults neither path is a test file here")
        with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_TEST_ROOTS": "e2e/,staging/github.com/loft-sh/vcluster/e2e/",
                                          "FLAKE_AUTOPILOT_PATH_MAP": "vendor/github.com/loft-sh/vcluster/=staging/github.com/loft-sh/vcluster/"}):
            self.assertEqual([x for x in candidates(ticket(desc)) if x["kind"] == "file"], [{"text": staged, "kind": "file", "line": 42}],
                             "the reported path, the staged path and the runner path are one candidate, the path the catalog names")
            catalog = {"window": CATALOG["window"], "specs": {"CoreDNS resolves the host": spec(staged, 40), "CoreDNS resolves itself": spec(staged, 80)}}
            r = resolve(ticket(f"Fails in `{reported}:42`"), catalog)
            self.assertEqual((r["status"], r["matched_by"], r["spec"]["full_name"]), ("one", "file", "CoreDNS resolves the host"),
                             "Piotr on github-actions#434: a vcluster-pro ticket with the vendor path found no file candidate")

    def test_short_quotes_and_label_lists_are_no_candidates(self):
        c = candidates(ticket('The VCI reports "Pending" and labels "core, pr, e2e" while "vCluster seems to be offline" shows'))
        self.assertEqual([x["text"] for x in c if x["kind"] == "quoted"], ["vCluster seems to be offline"])

    def test_norm_and_expand(self):
        self.assertEqual(norm('A > B [BeforeAll] > "C"  D'), "a b c d")
        self.assertEqual(expand("with <token_inline|token_secret> auth"), ["with token_inline auth", "with token_secret auth"])


class ResolveTest(unittest.TestCase):
    def test_exact_name_on_the_spec_line_is_one(self):
        r = resolve(ticket("## Failing test\n\n`virtualclusterinstances.management.loft.sh/v1 > Access Agentless Virtual Cluster Instance [BeforeAll] > access via platform works` `[managementv1, pr]`"), CATALOG)
        self.assertEqual((r["status"], r["matched_by"], r["spec"]["full_name"], r["spec"]["how"]), ("one", "spec-line", AGENTLESS, "exact"))
        self.assertEqual((r["spec"]["in_latest"], r["spec"]["fails_in_window"], r["spec"]["passes_in_window"], r["spec"]["last_failed"]), (True, 0, 3, None))

    def test_partial_name_is_one_by_contains(self):
        r = resolve(ticket("## Failing test\n\n* `Access Agentless Virtual Cluster Instance access via platform works`"), CATALOG)
        self.assertEqual((r["status"], r["spec"]["full_name"], r["spec"]["how"]), ("one", AGENTLESS, "contains"))

    def test_spec_line_that_names_one_spec_is_not_widened_by_later_phrases(self):
        r = resolve(ticket("* Spec: `Access Agentless Virtual Cluster Instance access via platform works`\n* Also `managed standalone with agent` fails and `e2e/test_storage_v1/test_access_key_metrics_scope.go:544`"), CATALOG)
        self.assertEqual((r["status"], r["matched_by"], r["spec"]["full_name"]), ("one", "spec-line", AGENTLESS))

    def test_two_variants_named_by_phrases_is_many(self):
        r = resolve(ticket("* Spec: `Standalone Snapshot Connected Platform > survives snapshot/restore` `[standalone, pr]`\n  * **A11** — `managed standalone with agent`\n  * **A12** — `API-key standalone (no agent)`\n* Site: `snapshot_connected_platform.go:443`"), CATALOG)
        self.assertEqual((r["status"], r["matched_by"], r["match_count"]), ("many", "text", 2))
        self.assertEqual([m["full_name"] for m in r["matches"]], [A11, A12], "the one that failed lately comes first")
        self.assertIsNone(r["spec"])

    def test_alternation_names_both_specs(self):
        r = resolve(ticket("Spec `Vault Integration SharedSecrets with <token_inline|token_secret> authentication [It] should sync from Vault secrets with kv1 engine` fails"), CATALOG)
        self.assertEqual((r["status"], r["match_count"]), ("many", 2))
        self.assertEqual({m["how"] for m in r["matches"]}, {"exact"})

    def test_exact_hits_beat_partial_ones(self):
        r = resolve(ticket("Spec `per-instance metrics gating via management SelfSubjectAccessReview allows the member once added to the instance spec.access` and `per-instance metrics gating via management SelfSubjectAccessReview`"), CATALOG)
        self.assertEqual((r["status"], r["spec"]["full_name"], r["spec"]["how"]), ("one", METRICS, "exact"))

    def test_a_phrase_longer_than_the_spec_name_matches_only_a_long_name(self):
        r = resolve(ticket("Spec `the nightly runs Old Spec that was renamed last week every day`"), CATALOG)
        self.assertEqual((r["status"], r["spec"]["full_name"], r["spec"]["how"]), ("one", RENAMED, "contains"))
        self.assertEqual(resolve(ticket("Spec `something with Short spec name inside it`"), CATALOG)["status"], "none", "a short name inside a phrase proves nothing")
        self.assertEqual(resolve(ticket("* Spec: `ab cd ef gh`"), CATALOG)["status"], "none", "under the character floor nothing matches")

    def test_two_specs_on_the_same_line_are_not_pinned_by_a_line(self):
        r = resolve(ticket("fails at `e2e/test_integrations/test_vault.go:700`"), CATALOG)
        self.assertEqual((r["status"], r["match_count"], {m["how"] for m in r["matches"]}), ("many", 3, {"file"}))

    def test_container_specs_and_suite_follow_the_spec(self):
        r = resolve(ticket("Spec `Vault Integration SharedSecrets with token_inline authentication should sync from Vault secrets with kv1 engine`"), CATALOG)
        self.assertEqual(r["spec"]["container_specs"], ["Vault Integration SharedSecrets with token_inline authentication should list the secrets", VAULT_INLINE])
        self.assertEqual(r["spec"]["suite"], "vCluster Platform E2E Suite")

    def test_file_and_line_pick_the_nearest_it_above(self):
        r = resolve(ticket("fails at `e2e/test_storage_v1/test_access_key_metrics_scope.go:544`"), CATALOG)
        self.assertEqual((r["status"], r["matched_by"], r["spec"]["full_name"], r["spec"]["how"]), ("one", "file", METRICS, "file-line"))

    def test_file_alone_lists_every_spec_in_it(self):
        r = resolve(ticket("Flaky failure in `e2e/test_storage_v1/test_access_key_metrics_scope.go`."), CATALOG)
        self.assertEqual((r["status"], r["match_count"], {m["how"] for m in r["matches"]}), ("many", 2, {"file"}))

    def test_bare_file_name_matches_by_its_basename(self):
        r = resolve(ticket("the last-run spec (`sleepmode.go:91`) is blamed"), CATALOG)
        self.assertEqual((r["status"], r["spec"]["full_name"]), ("one", SLEEP))

    def test_code_line_counts_only_when_exact(self):
        r = resolve(ticket("```\nVirtual Cluster Instance sleep mode [It] Creates a virtual cluster instance and validates sleep and wakeup functionality\n```"), CATALOG)
        self.assertEqual((r["status"], r["matched_by"], r["spec"]["full_name"]), ("one", "code-line", SLEEP))
        r = resolve(ticket("```\nVirtual Cluster Instance sleep mode Creates a virtual cluster instance\n```"), CATALOG)
        self.assertEqual(r["status"], "none")

    def test_quoted_name_in_the_body_counts_after_the_phrases(self):
        r = resolve(ticket('* Ginkgo blames the last-run spec (`sleepmode.go:999`, "Creates a virtual cluster instance and validates sleep and wakeup functionality"), so the name misleads.\n* The `kind delete cluster` step hangs.'), CATALOG)
        self.assertEqual((r["status"], r["matched_by"], r["spec"]["full_name"], r["spec"]["how"]), ("one", "quoted", SLEEP, "contains"))
        c = candidates(ticket('The VCI says "vCluster seems to be offline" and `kubectl` shows "Pending"'))
        self.assertEqual([x["text"] for x in c if x["kind"] == "quoted"], ["vCluster seems to be offline"], "short quotes are not spec names")

    def test_a_file_next_to_the_phrases_keeps_the_specs_in_that_file(self):
        r = resolve(ticket("Both `Access Agentless Virtual Cluster Instance access via platform works` and `denies a stranger` fail, see `e2e/test_storage_v1/test_access_key_metrics_scope.go`"), CATALOG)
        self.assertEqual((r["status"], r["matched_by"], r["spec"]["full_name"]), ("one", "text", METRICS_DENY))
        other = resolve(ticket("Both `Access Agentless Virtual Cluster Instance access via platform works` and `denies a stranger` fail, helper at `e2e/helper/snapshot.go:20`"), CATALOG)
        self.assertEqual((other["status"], other["match_count"]), ("many", 2), "a file with no spec in it narrows nothing")

    def test_two_named_files_keep_the_specs_of_both(self):
        both = resolve(ticket("Both `Access Agentless Virtual Cluster Instance access via platform works` and `denies a stranger` fail, see `e2e/test_storage_v1/test_access_key_metrics_scope.go` and `e2e/test_management_v1/test_virtual_cluster_instance_agentless.go:120`"), CATALOG)
        self.assertEqual((both["status"], sorted(m["full_name"] for m in both["matches"])), ("many", sorted([AGENTLESS, METRICS_DENY])))

    def test_a_line_in_the_shared_file_does_not_pick_one_variant(self):
        r = resolve(ticket("Spec `Standalone Snapshot Connected Platform > survives snapshot/restore`\n* `managed standalone with agent`\n* `API-key standalone (no agent)`\n* Site: `snapshot_connected_platform.go:443` in the shared helper"), CATALOG)
        self.assertEqual((r["status"], [m["full_name"] for m in r["matches"]]), ("many", [A11, A12]))

    def test_nothing_matches_is_none(self):
        r = resolve(ticket("## Symptom\n\nThe `kind` cluster delete hangs in `docker rm -f` on the runner."), CATALOG)
        self.assertEqual((r["status"], r["matched_by"], r["matches"], r["spec"]), ("none", "", [], None))

    def test_spec_gone_from_the_latest_report_still_resolves(self):
        r = resolve(ticket("* Spec: `Old Spec that was renamed last week`"), CATALOG)
        self.assertEqual((r["status"], r["spec"]["in_latest"], r["spec"]["last_ran"]["run_id"], r["spec"]["file_live"]), ("one", False, 99, 0))

    def test_in_latest_and_file_live_read_the_newest_report_night(self):
        cat = json.loads(json.dumps(CATALOG))
        cat["window"][0]["report_found"] = False
        for sp in cat["specs"].values():
            sp["history"][0] = "no-report"
        r = resolve(ticket("Spec `per-instance metrics gating via management SelfSubjectAccessReview allows the member once added to the instance spec.access`"), cat)
        self.assertEqual((r["spec"]["in_latest"], r["spec"]["file_live"]), (True, 1), "the night without a report is skipped; the other spec of the file ran")
        cat["specs"][METRICS_DENY]["history"][1] = "absent"
        r = resolve(ticket("Spec `per-instance metrics gating via management SelfSubjectAccessReview allows the member once added to the instance spec.access`"), cat)
        self.assertEqual(r["spec"]["file_live"], 0)


class CatalogTest(unittest.TestCase):
    def test_catalog_keeps_the_newest_location_and_fills_the_gaps(self):
        def report(name, state, line):
            return {"specs": {name: {"state": state, "file": "e2e/a.go", "line": line, "labels": ["core"], "containers": ["A"], "leaf": "b"}}}
        runs = [run(0), run(1), run(2), run(3)]
        parsed = [report("A b", "failed", 20), None, report("A b", "passed", 10), {"specs": {}}]
        cat = catalog_of(runs, parsed)
        self.assertEqual(cat["specs"]["A b"]["history"], ["failed", "no-report", "passed", "absent"])
        self.assertEqual(cat["specs"]["A b"]["line"], 20)
        self.assertEqual([w["report_found"] for w in cat["window"]], [True, False, True, True])


class LinearTest(unittest.TestCase):
    def fake_urlopen(self, payload):
        def opener(req, timeout=0):
            self.request = req
            return io.BytesIO(json.dumps(payload).encode())
        return opener

    def test_read_ticket_uses_the_key_from_the_token_needs(self):
        issue = {"id": "u1", "identifier": "ENGQA-1392", "title": "T", "description": "D", "url": "https://linear.app/loft/issue/ENGQA-1392", "state": {"name": "Backlog", "type": "backlog"}, "team": {"key": "ENGQA"}, "labels": {"nodes": [{"name": "kind-bug"}]}}
        with mock.patch("urllib.request.urlopen", self.fake_urlopen({"data": {"issue": issue}})):
            t = read_ticket("ENGQA-1392", "lin_api_abc")
            self.assertEqual(self.request.get_header("Authorization"), "lin_api_abc")
            read_ticket("ENGQA-1392", "lin_oauth_abc")
            self.assertEqual(self.request.get_header("Authorization"), "Bearer lin_oauth_abc")
        self.assertEqual(json.loads(self.request.data)["variables"], {"id": "ENGQA-1392"})
        self.assertEqual(t, {"id": "ENGQA-1392", "uuid": "u1", "title": "T", "description": "D", "url": "https://linear.app/loft/issue/ENGQA-1392", "state": {"name": "Backlog", "type": "backlog"}, "team": "ENGQA", "labels": ["kind-bug"]})

    def test_errors_and_missing_tickets_raise(self):
        with mock.patch("urllib.request.urlopen", self.fake_urlopen({"errors": [{"message": "Entity not found"}]})):
            with self.assertRaises(RuntimeError):
                read_ticket("ENGQA-9", "lin_api_abc")
        with mock.patch("urllib.request.urlopen", self.fake_urlopen({"data": {"issue": None}})):
            with self.assertRaises(RuntimeError):
                read_ticket("ENGQA-9", "lin_api_abc")


class OutputTest(unittest.TestCase):
    def test_summary_and_outputs(self):
        r = resolve(ticket("* Spec: `Standalone Snapshot Connected Platform > survives snapshot/restore`\n  * `managed standalone with agent`\n  * `API-key standalone (no agent)`", title="Flaky: snapshot"), CATALOG)
        with tempfile.TemporaryDirectory() as d:
            write_summary(os.path.join(d, "summary.md"), r)
            write_outputs(os.path.join(d, "out"), r)
            with open(os.path.join(d, "summary.md")) as f:
                text = f.read()
            self.assertIn("[ENGQA-1](https://linear.app/loft/issue/ENGQA-1) Flaky: snapshot (Backlog)", text)
            self.assertIn("Found 2 candidate specs, by text", text)
            self.assertIn(f"| {A11} | contains | `✗✓✓` | 1 / 2 | [100](https://x/runs/100) 2026-11-19 |", text)
            self.assertIn(f"| {A12} | contains | `✓✓✓` | 0 / 3 | none in the window |", text)
            self.assertEqual(outputs_of(os.path.join(d, "out")), {"ticket-found": "true", "spec-status": "many", "spec-name": ""})

    def test_main_from_files(self):
        with tempfile.TemporaryDirectory() as d:
            paths = {k: os.path.join(d, k) for k in ("ticket.json", "catalog.json", "out/ticket.json", "gh-out", "summary.md")}
            with open(paths["ticket.json"], "w") as f:
                json.dump(ticket("## Failing test\n\n* `Access Agentless Virtual Cluster Instance access via platform works`"), f)
            with open(paths["catalog.json"], "w") as f:
                json.dump(CATALOG, f)
            res = subprocess.run([sys.executable, SCRIPT, "--ticket-json", paths["ticket.json"], "--catalog", paths["catalog.json"], "--requester", "user-1", "--out", paths["out/ticket.json"], "--github-output", paths["gh-out"], "--summary", paths["summary.md"]], capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)
            with open(paths["out/ticket.json"]) as f:
                out = json.load(f)
            self.assertEqual((out["status"], out["spec"]["full_name"], out["ticket"]["requester"], out["repo"]), ("one", AGENTLESS, "user-1", "loft-sh/loft-enterprise"))
            self.assertEqual(outputs_of(paths["gh-out"])["spec-name"], AGENTLESS)
            with open(paths["summary.md"]) as f:
                self.assertIn("Found one spec, by its spec-line", f.read())

    def test_main_stops_when_no_report_could_be_read(self):
        with tempfile.TemporaryDirectory() as d:
            empty = {"window": [dict(run(0), report_found=False), dict(run(1), report_found=False)], "specs": {}}
            with open(os.path.join(d, "ticket.json"), "w") as f:
                json.dump(ticket("* Spec: `Access Agentless Virtual Cluster Instance access via platform works`"), f)
            with open(os.path.join(d, "catalog.json"), "w") as f:
                json.dump(empty, f)
            res = subprocess.run([sys.executable, SCRIPT, "--ticket-json", os.path.join(d, "ticket.json"), "--catalog", os.path.join(d, "catalog.json"), "--out", os.path.join(d, "t.json")], capture_output=True, text=True)
            self.assertEqual(res.returncode, 1)
            self.assertIn("none of the last 2 nightlies had a readable report", res.stderr)
            self.assertFalse(os.path.exists(os.path.join(d, "t.json")))

    def test_summary_flags_a_spec_missing_from_the_newest_report(self):
        r = resolve(ticket("* Spec: `Old Spec that was renamed last week`"), CATALOG)
        with tempfile.TemporaryDirectory() as d:
            write_summary(os.path.join(d, "s.md"), r)
            with open(os.path.join(d, "s.md")) as f:
                self.assertIn("- The spec is absent from the newest report and from 1 of the 3 nightlies; the next step decides whether it is gone", f.read())

    def test_summary_counts_the_nights_with_a_report(self):
        cat = json.loads(json.dumps(CATALOG))
        cat["window"][2]["report_found"] = False
        r = resolve(ticket("* Spec: `Access Agentless Virtual Cluster Instance access via platform works`"), cat)
        with tempfile.TemporaryDirectory() as d:
            write_summary(os.path.join(d, "s.md"), r)
            with open(os.path.join(d, "s.md")) as f:
                self.assertIn("- Reports read: 2 of 3 nightlies", f.read())

    def test_main_rejects_a_bad_issue_id_and_a_missing_token(self):
        with tempfile.TemporaryDirectory() as d:
            env = {k: v for k, v in os.environ.items() if k not in ("LINEAR_TOKEN", "QA_BOT_CLIENT_ID", "QA_BOT_CLIENT_SECRET")}
            res = subprocess.run([sys.executable, SCRIPT, "--issue-id", "nope", "--out", os.path.join(d, "t.json")], capture_output=True, text=True, env=env)
            self.assertEqual(res.returncode, 1)
            self.assertIn("issue-id must look like ENGQA-1392", res.stderr)
            res = subprocess.run([sys.executable, SCRIPT, "--issue-id", "ENGQA-1392", "--out", os.path.join(d, "t.json")], capture_output=True, text=True, env=env)
            self.assertEqual(res.returncode, 1)
            self.assertIn("neither QA_BOT_CLIENT_SECRET nor LINEAR_TOKEN is set", res.stderr)


MINTED = json.dumps({"access_token": "minted", "token_type": "Bearer", "expires_in": 2591999}).encode()


class LinearTokenTest(unittest.TestCase):
    def mint(self, answer, actions=""):
        seen = []

        def send(req, timeout):
            seen.append((req, timeout))
            if isinstance(answer, Exception):
                raise answer
            return io.BytesIO(answer)
        with mock.patch.dict(os.environ, {"GITHUB_ACTIONS": actions}), redirect_stdout(io.StringIO()) as out:
            return ticket_spec.mint_token("client", "s3cret", send=send), seen, out.getvalue()

    def test_the_request_is_the_client_credentials_grant_with_the_scope_set_the_other_consumers_use(self):
        token, ((req, timeout),), printed = self.mint(MINTED)
        self.assertEqual(token, "minted")
        self.assertEqual((req.full_url, req.get_method(), req.get_header("Content-type"), timeout), ("https://api.linear.app/oauth/token", "POST", "application/x-www-form-urlencoded", 30))
        self.assertEqual(urllib.parse.parse_qs(req.data.decode()), {"grant_type": ["client_credentials"], "scope": ["read,write,app:mentionable"], "client_id": ["client"], "client_secret": ["s3cret"]},
                         "another scope set makes Linear revoke the receiver's and the fixer's tokens")
        self.assertIsNone(req.get_header("Authorization"))
        self.assertEqual(printed, "", "outside a runner the token is never printed")

    def test_on_a_runner_the_token_is_masked(self):
        self.assertEqual(self.mint(MINTED, actions="true")[2], "::add-mask::minted\n")

    def test_a_refused_or_broken_request_fails_without_the_secret_or_the_answer(self):
        refused = urllib.error.HTTPError(ticket_spec.TOKEN_URL, 401, "Unauthorized", {}, io.BytesIO(b'{"error": "invalid_client", "echo": "s3cret"}'))
        for answer, want in ((refused, "HTTP 401"), (urllib.error.URLError("down"), "no usable answer"), (b"not json", "no usable answer"), (b"[]", "no usable answer"),
                             (b'{"access_token": " "}', "without a token"), (b'{"access_token": 7}', "without a token")):
            with self.subTest(want=want, answer=answer), self.assertRaisesRegex(RuntimeError, want) as e:
                self.mint(answer)
            self.assertNotIn("s3cret", str(e.exception))
            self.assertIsNone(e.exception.__cause__)

    def test_a_set_secret_mints_and_never_falls_back_to_the_stored_key(self):
        with mock.patch.object(ticket_spec, "mint_token", return_value="minted") as mint:
            self.assertEqual(ticket_spec.linear_token({"LINEAR_TOKEN": "stored"}), "stored")
            self.assertEqual(ticket_spec.linear_token({"QA_BOT_CLIENT_ID": "client", "QA_BOT_CLIENT_SECRET": " "}), "", "an id alone is no credential")
            mint.assert_not_called()
            self.assertEqual(ticket_spec.linear_token({"QA_BOT_CLIENT_ID": " client ", "QA_BOT_CLIENT_SECRET": "s3cret\n", "LINEAR_TOKEN": "stored"}), "minted")
            mint.assert_called_once_with("client", "s3cret")
            with self.assertRaisesRegex(RuntimeError, "QA_BOT_CLIENT_SECRET is set without QA_BOT_CLIENT_ID"):
                ticket_spec.linear_token({"QA_BOT_CLIENT_SECRET": "s3cret", "LINEAR_TOKEN": "stored"})
        with mock.patch.object(ticket_spec, "mint_token", side_effect=RuntimeError("refused")), self.assertRaisesRegex(RuntimeError, "refused"):
            ticket_spec.linear_token({"QA_BOT_CLIENT_ID": "client", "QA_BOT_CLIENT_SECRET": "s3cret", "LINEAR_TOKEN": "stored"})

    def run_main(self, env, mint):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "catalog.json"), "w") as f:
                json.dump(CATALOG, f)
            argv = ["ticket_spec.py", "--issue-id", "ENGQA-1392", "--catalog", os.path.join(d, "catalog.json"), "--out", os.path.join(d, "t.json")]
            read = mock.Mock(return_value=ticket("* Spec: `Access Agentless Virtual Cluster Instance access via platform works`"))
            with mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, env), mock.patch.object(ticket_spec, "mint_token", mint), \
                    mock.patch.object(ticket_spec, "read_ticket", read), redirect_stderr(io.StringIO()) as err:
                return ticket_spec.main(), read, err.getvalue()

    def test_main_reads_the_ticket_with_the_minted_token_and_stops_when_it_cannot_mint(self):
        creds = {"QA_BOT_CLIENT_ID": "client", "QA_BOT_CLIENT_SECRET": "s3cret", "LINEAR_TOKEN": "stored"}
        code, read, _ = self.run_main(creds, mock.Mock(return_value="minted"))
        self.assertFalse(code)
        read.assert_called_once_with("ENGQA-1392", "minted")
        code, read, err = self.run_main(creds, mock.Mock(side_effect=RuntimeError("Linear refused the QA Bot token request (HTTP 401)")))
        self.assertEqual(code, 1)
        read.assert_not_called()
        self.assertIn("::error::could not read ENGQA-1392: Linear refused the QA Bot token request (HTTP 401)", err)
        code, read, _ = self.run_main({"QA_BOT_CLIENT_ID": "", "QA_BOT_CLIENT_SECRET": "", "LINEAR_TOKEN": "stored"}, mock.Mock(side_effect=AssertionError("no mint")))
        self.assertFalse(code)
        read.assert_called_once_with("ENGQA-1392", "stored")


if __name__ == "__main__":
    unittest.main()
