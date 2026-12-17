import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import collect_nightly  # noqa: E402
from collect_nightly import build, classify, neighbours_of, parse_report, parse_time, redact, redact_values, write_output  # noqa: E402


def it(name, state, labels=None, hierarchy=("Suite",), leaf_labels=None, process=3, start=None, end=None):
    return {
        "StartTime": start, "EndTime": end,
        "LeafNodeType": "It",
        "ContainerHierarchyTexts": list(hierarchy),
        "ContainerHierarchyLabels": [list(labels or [])],
        "LeafNodeLabels": leaf_labels,
        "LeafNodeText": name,
        "State": state,
        "LeafNodeLocation": {
            "FileName": "/home/runner/work/loft-enterprise/loft-enterprise/e2e/a_test.go",
            "LineNumber": 10,
        },
        "Failure": {"Message": "Timed out", "Location": {"FileName": "/x/e2e/a_test.go", "LineNumber": 12}}
        if state == "failed" else None,
        "ParallelProcess": process,
        "NumAttempts": 1,
    }


def report(*specs, succeeded=None, reasons=None):
    return [{
        "SuiteDescription": "vCluster Platform E2E Suite",
        "SuiteSucceeded": all(s["State"] in ("passed", "skipped", "pending") for s in specs) if succeeded is None else succeeded,
        "SpecialSuiteFailureReasons": reasons or [],
        "SpecReports": list(specs),
    }]


class SettingsTest(unittest.TestCase):
    def test_a_reported_path_is_mapped_to_the_tree_and_the_roots_end_in_a_slash(self):
        with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_PATH_MAP": "vendor/github.com/loft-sh/vcluster/=staging/github.com/loft-sh/vcluster/", "FLAKE_AUTOPILOT_TEST_ROOTS": "e2e, staging/github.com/loft-sh/vcluster/e2e/"}):
            marker = collect_nightly.RUNNER_PATH_MARKER
            self.assertEqual(collect_nightly.trim_path(f"/home/runner/work{marker}vendor/github.com/loft-sh/vcluster/e2e/coredns/coredns.go"),
                             "staging/github.com/loft-sh/vcluster/e2e/coredns/coredns.go", "the symlink the report prints becomes the directory the tree has")
            self.assertEqual(collect_nightly.trim_path(f"/home/runner/work{marker}e2e/x.go"), "e2e/x.go", "a path under no mapped prefix stays")
            self.assertEqual(collect_nightly.test_roots(), ("e2e/", "staging/github.com/loft-sh/vcluster/e2e/"))
        with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_PATH_MAP": "", "FLAKE_AUTOPILOT_TEST_ROOTS": ""}):
            self.assertEqual(collect_nightly.trim_path(f"/home/runner/work{marker}e2e/x.go"), "e2e/x.go")
            self.assertEqual(collect_nightly.test_roots(), ("e2e/",), "the loft-enterprise default when the setting is empty")

    def test_the_repositorys_settings_come_from_the_environment_and_fall_back_to_loft_enterprise(self):
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "loft-sh/loft-enterprise"}, clear=False):
            self.assertEqual(collect_nightly.runner_path_marker(), "/loft-enterprise/loft-enterprise/")
        with mock.patch.dict(os.environ, {"GITHUB_REPOSITORY": "loft-sh/vcluster-pro"}, clear=False):
            self.assertEqual(collect_nightly.runner_path_marker(), "/vcluster-pro/vcluster-pro/", "the marker follows the repository the workflow runs in")
        self.assertEqual(collect_nightly.runner_path_marker("loft-sh/vcluster"), "/vcluster/vcluster/")
        env = {k: v for k, v in os.environ.items() if not k.startswith("FLAKE_AUTOPILOT_")}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(collect_nightly.report_artifact(), "ginkgo-report")
            self.assertEqual(collect_nightly.setting("IGNORED_LABELS", ""), "")
        with mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_REPORT_ARTIFACT": "oss-ginkgo-report", "FLAKE_AUTOPILOT_E2E_OPTIONAL_INPUTS": ""}, clear=False):
            self.assertEqual(collect_nightly.report_artifact(), "oss-ginkgo-report")
            self.assertEqual(collect_nightly.setting("E2E_OPTIONAL_INPUTS", "ginkgo-repeat"), "", "a setting that is present but empty is empty, not the default")


class GhApiTest(unittest.TestCase):
    def test_binary_response_allows_ansi_and_keeps_raw_bytes(self):
        body = b"failed \x1b[31mred\x1b[0m\n"

        def gh(cmd, *, check, capture_output):
            self.assertTrue(check)
            self.assertTrue(capture_output)
            if "--allow-escape-sequences" not in cmd:
                raise subprocess.CalledProcessError(1, cmd, stderr=b"terminal escape sequences")
            return subprocess.CompletedProcess(cmd, 0, stdout=body)

        with mock.patch.object(collect_nightly.subprocess, "run", side_effect=gh) as run:
            self.assertEqual(collect_nightly.gh_api("repos/owner/repo/actions/jobs/1/logs", binary=True), body)
        run.assert_called_once_with(
            ["gh", "api", "--allow-escape-sequences", "repos/owner/repo/actions/jobs/1/logs"],
            check=True, capture_output=True,
        )

    def test_json_response_does_not_change_cli_arguments(self):
        with mock.patch.object(collect_nightly.subprocess, "run", return_value=subprocess.CompletedProcess(
                ["gh"], 0, stdout=b'{"id":1}')) as run:
            self.assertEqual(collect_nightly.gh_api("repos/owner/repo"), {"id": 1})
        run.assert_called_once_with(["gh", "api", "repos/owner/repo"], check=True, capture_output=True)


class ClassifyTest(unittest.TestCase):
    def test_failing_in_every_run_is_broken(self):
        self.assertEqual(classify(["failed"] * 14), ("broken", 14))

    def test_three_failures_in_a_row_after_passes_is_broken(self):
        self.assertEqual(classify(["failed", "failed", "failed", "passed", "passed"]), ("broken", 3))

    def test_earlier_failure_between_passes_is_flaky(self):
        self.assertEqual(classify(["failed", "passed", "passed", "failed", "passed"]), ("flaky", 1))

    def test_first_failure_in_window_is_new(self):
        self.assertEqual(classify(["failed", "passed", "passed", "passed"]), ("new", 1))

    def test_absent_and_missing_reports_do_not_break_the_streak(self):
        self.assertEqual(classify(["failed", "no-report", "failed", "absent", "failed", "passed"]), ("broken", 3))

    def test_skipped_runs_are_not_counted_as_passes(self):
        self.assertEqual(classify(["timedout", "skipped", "skipped", "failed", "failed"]), ("broken", 3))

    def test_fewer_than_three_runs_with_data_is_new_not_broken(self):
        self.assertEqual(classify(["timedout", "skipped", "skipped"]), ("new", 1))
        self.assertEqual(classify(["failed", "absent", "no-report"]), ("new", 1))
        self.assertEqual(classify(["failed", "failed", "absent"]), ("new", 2))
        self.assertEqual(classify(["failed", "failed", "failed"]), ("broken", 3))


class RedactTest(unittest.TestCase):
    def test_secret_shaped_strings_are_replaced(self):
        cases = {
            'echo "ADMIN_PASSWORD=test>*_[>"': 'echo "ADMIN_PASSWORD=[redacted]"',
            "Authorization: Bearer abcdefghijklmnopqrstuvwxyz0123": "Authorization: [redacted]",
            "token eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJlLXNpZ25hdHVyZQ": "token [redacted]",
            "key AKIAIOSFODNN7EXAMPLE used": "key [redacted] used",
            '{"token": "abc123XYZ789", "name": "x"}': '{"token": "[redacted]", "name": "x"}',
            "client-certificate-data: LS0tLS1CRUdJTi==": "client-certificate-data: [redacted]",
            '{"client-key-data": "LS0tLS1CRUdJTi=="}': '{"client-key-data": "[redacted]"}',
            "client-key-data: |\n    LS0tLS1C\n    RUdJTi==\nserver: https://x": "client-key-data: |\n    [redacted]\nserver: https://x",
            "client-key-data: |\n    LS0tLS1C\n    RUdJTi==\n    token: x\n": "client-key-data: |\n    [redacted]\n    token: x\n",
            "Authorization: BEARER abcdefghijklmnopqrstuvwxyz0123": "Authorization: [redacted]",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIE\n-----END RSA PRIVATE KEY-----": "[redacted]",
            "kubeadm join 10.0.0.1:6443 --token abcdef.0123456789abcdef": "kubeadm join 10.0.0.1:6443 --token [redacted]",
            "password: hunter2hunter2": "password: [redacted]",
            "password2: hunter2": "password2: [redacted]",
            "postgres://loft:s3cr3tPass@db.default:5432/loft?sslmode=disable": "postgres://loft:[redacted]@db.default:5432/loft?sslmode=disable",
            "Authorization: Basic bG9mdDpodW50ZXIyaHVudGVyMg==": "Authorization: [redacted]",
            "token: 0123456789abcdef0123456789abcdef": "token: [redacted]",
            "kubeadm join --control-plane --certificate-key 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef": "kubeadm join --control-plane --certificate-key [redacted]",
            "certificateKey: 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef": "certificateKey: [redacted]",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIE\nMIIF": "[redacted]",
            "redis://:s3cret@redis.loft:6379": "redis://:[redacted]@redis.loft:6379",
            "https://0123456789abcdef0123456789abcdef@o1.ingest.sentry.io/1": "https://[redacted]@o1.ingest.sentry.io/1",
            "sql.Open: loft:Passw0rd!@tcp(db:3306)/audit": "sql.Open: loft:[redacted]@tcp(db:3306)/audit",
            "platform login https://p.loft --access-key nkvpH7F9fKq2LmN8xYzABCD --insecure=true": "platform login https://p.loft --access-key [redacted] --insecure=true",
            "helm registry login ghcr.io --username x --password hunter2": "helm registry login ghcr.io --username x --password [redacted]",
            "passphrase: correct-horse": "passphrase: [redacted]",
            "tls.key: LS0tLS1CRUdJTiBSU0EgUFJJVkFURSBLRVktLS0tLQpNSUlF": "tls.key: [redacted]",
            "config: YXBpVmVyc2lvbjogdjEKY2x1c3RlcnM6Ci0gY2x1c3Rlcjo=": "config: [redacted]",
            ".dockerconfigjson: eyJhdXRocyI6eyJnaGNyLmlvIjp7ImF1dGgiOiJZVzUyWlhOb09tZG9j": ".dockerconfigjson: [redacted]",
            "Authorization: Basic cm9vdDp0b29y": "Authorization: [redacted]",
            '"private_key_id": "0123456789abcdef0123456789abcdef01234567"': '"private_key_id": "[redacted]"',
            'password: "correct horse battery staple"': 'password: "[redacted]"',
            '--password "a b c" --user x': '--password "[redacted]" --user x',
            'vcluster login --password "" --insecure': 'vcluster login --password "" --insecure',  # an unset variable is the failure to see
            '{"password":"ab,cd","user":"x"}': '{"password":"[redacted]","user":"x"}',
            "password: |\n  hunter2hunter2\nusername: admin": "password: |\n    [redacted]\nusername: admin",
            ".dockerconfigjson: |\n  abcdef0123456789\nkind: Secret": ".dockerconfigjson: |\n    [redacted]\nkind: Secret",
            "certificate-key: |\n  0123abcd\nfoo: bar": "certificate-key: |\n    [redacted]\nfoo: bar",
            "stringData:\n  password: >-\n    line one\n    line two\n  user: admin": "stringData:\n  password: >-\n      [redacted]\n  user: admin",
            "password: 'it''s a secret'": "password: '[redacted]'",
            '{"password":"ab\\"cd","user":"x"}': '{"password":"[redacted]","user":"x"}',
            "password: |\n  line one\n\n  line two\nuser: admin": "password: |\n    [redacted]\nuser: admin",
            "token: |\n  0123456789abcdef0123456789abcdef01234567\nnext: x": "token: |\n    [redacted]\nnext: x",
        }
        for raw, want in cases.items():
            self.assertEqual(redact(raw), want, raw)

    def test_ordinary_text_is_untouched(self):
        for text in ("Operation cannot be fulfilled on virtualclusterinstances", "resourceVersion: 1234",
                     "https://host:8443/path?x=a@b", "oci://ghcr.io/loft-sh/charts", "ghcr.io/loft-sh/vcluster@sha256:0123456789abcdef",
                     "STEP: writing a join script for exactly that node and token into the machine's cloud-init", "", None,
                     "https://anvesh@github.com/loft-sh/x.git", "mysql://root:@tcp(db:3306)/loft", "basic authentication is enabled",
                     "kubectl --token-file /var/run/secrets/kubernetes.io/serviceaccount/token get pods", "docker login --password-stdin ghcr.io",
                     "vcluster create x --secret-name vc-foo", "secretsPath: /vault/secrets/app", "PWD=/home/runner/work/loft-enterprise",
                     'echo PRIVATE_KEY_TEST="${PRIVATE_KEY_TEST}" >> "$GITHUB_ENV"', "privateKey: /etc/ssh/id_rsa"):
            self.assertEqual(redact(text), text)

    def test_kubernetes_names_in_secret_shaped_fields_stay_readable(self):
        for text in ("imagePullSecret: regcred", "secret: default/my-tls", "tokenReview: denied", "secretName: my-tls.v2"):
            self.assertEqual(redact(text), text, text)
        for text in ("password=hunter2", "ADMIN_PASSWORD=hunter2", "password=Hunter2x9!"):
            self.assertEqual(redact(text), text.split("=")[0] + "=[redacted]", "a password has no shape, so every value goes")
        self.assertEqual(redact("passwordSecretRef: regcred"), "passwordSecretRef: regcred", "a key that points at a password keeps the name")

    def test_suite_failure_reasons_are_redacted(self):
        rep = [{"SuiteSucceeded": False, "SpecialSuiteFailureReasons": ["BeforeSuite: login failed with password=Hunter2x9!"], "SpecReports": []}]
        self.assertEqual(parse_report(rep)["special_failure_reasons"], ["BeforeSuite: login failed with password=[redacted]"])

    def test_redact_values_keeps_the_structure(self):
        got = redact_values({"reason": 'printed "ADMIN_PASSWORD=Example123!"', "evidence": ["Bearer abcdefghijklmnopqrstuvwxyz0123"], "n": 1})
        self.assertEqual(got, {"reason": 'printed "ADMIN_PASSWORD=[redacted]"', "evidence": ["[redacted]"], "n": 1})

    def test_outputs_use_the_heredoc_form(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "out")
            write_output(path, "groups", '[{"m": "100%0Aok"}]')
            write_output(path, "count", "1")
            with open(path) as f:
                text = f.read()
        self.assertRegex(text, r"^groups<<EOF_[0-9a-f]+\n\[\{\"m\": \"100%0Aok\"\}\]\nEOF_[0-9a-f]+\ncount<<EOF_[0-9a-f]+\n1\nEOF_[0-9a-f]+\n$")

    def test_failure_messages_are_redacted_at_the_source(self):
        spec = it("x", "failed")
        spec["Failure"]["Message"] = "login failed with password=Hunter2x9!"
        self.assertEqual(parse_report(report(spec))["specs"]["Suite x"]["failure_message"], "login failed with password=[redacted]")


class ParseReportTest(unittest.TestCase):
    def test_keeps_only_it_nodes_and_trims_runner_path(self):
        rep = report(
            {"LeafNodeType": "BeforeSuite", "LeafNodeText": "", "State": "passed"},
            it("scales a second node", "failed", ["core", "auto-nodes", "nightly"], ("Auto Nodes", "local k8s")),
        )
        got = parse_report(rep)
        self.assertEqual(got["counts"], {"failed": 1})
        spec = got["specs"]["Auto Nodes local k8s scales a second node"]
        self.assertEqual(spec["containers"], ["Auto Nodes", "local k8s"])
        self.assertEqual(spec["suite"], "vCluster Platform E2E Suite", "the rerun focus is anchored on it")
        self.assertEqual(spec["file"], "e2e/a_test.go")
        self.assertEqual(spec["failure_message"], "Timed out")
        self.assertEqual(spec["num_attempts"], 1)

    def test_labels_merge_container_and_leaf_labels_sorted_and_unique(self):
        rep = report(it("x", "failed", ["nightly", "feature: connector"], leaf_labels=["pr", "nightly"]))
        spec = parse_report(rep)["specs"]["Suite x"]
        self.assertEqual(spec["labels"], ["feature: connector", "nightly", "pr"])

    def test_null_container_label_groups_are_tolerated(self):
        spec = it("x", "failed")
        spec["ContainerHierarchyLabels"] = [None, ["feature: a"]]
        self.assertEqual(parse_report(report(spec))["specs"]["Suite x"]["labels"], ["feature: a"])

    def test_every_suite_in_the_report_is_read(self):
        rep = report(it("a", "passed")) + report(it("b", "failed"), reasons=["setup failed"])
        got = parse_report(rep)
        self.assertEqual(got["counts"], {"passed": 1, "failed": 1})
        self.assertIn("Suite b", got["specs"])
        self.assertFalse(got["suite_succeeded"])
        self.assertEqual(got["special_failure_reasons"], ["setup failed"])

    def test_suites_ginkgo_never_ran_are_counted_not_treated_as_suite_failures(self):
        """vcluster-pro runs several suites without --keep-going: after the first failing suite the rest report no specs
        and only Ginkgo's did-not-run reason, which is a consequence of the failure, not a suite failure of its own."""
        skipped = {"SuiteSucceeded": False, "SpecReports": [],
                   "SpecialSuiteFailureReasons": ["Suite did not run because prior suites failed and --keep-going is not set"]}
        marker = collect_nightly.RUNNER_PATH_MARKER
        got = parse_report(report(it("a", "failed")) + [{**skipped, "SuitePath": f"/home/runner/work{marker}{p}"} for p in ("e2e/selinux", "e2e/calico", "e2e/customer")])
        self.assertEqual(got["special_failure_reasons"], [])
        self.assertEqual(got["suites_not_run"], ["e2e/calico", "e2e/customer", "e2e/selinux"], "named by path, as a suite that never ran has no description")
        self.assertEqual(got["counts"], {"failed": 1})
        got = parse_report(report(it("a", "failed")) + [{**skipped, "SpecialSuiteFailureReasons": ["setup failed"]}])
        self.assertEqual(got["special_failure_reasons"], ["setup failed"], "a real suite failure on an empty suite still counts")
        self.assertEqual(got["suites_not_run"], [])

    def test_null_spec_reports_parse_as_empty(self):
        got = parse_report([{"SuiteSucceeded": False, "SpecialSuiteFailureReasons": ["setup failed"], "SpecReports": None}])
        self.assertEqual(got["specs"], {})
        self.assertEqual(got["special_failure_reasons"], ["setup failed"])


class RetryTest(unittest.TestCase):
    def test_a_brief_server_error_is_retried_twice_and_any_other_error_raises_at_once(self):
        """A 502 or a timeout from gh is retried with a short pause; a 404 is the answer and raises at once."""
        import subprocess as sp
        transient = [sp.CalledProcessError(1, "gh", stderr=b"HTTP 502 Bad Gateway"), sp.CalledProcessError(1, "gh", stderr=b"request timed out"),
                     sp.CompletedProcess(["gh"], 0, stdout=b'{"id": 1}')]
        slept = []
        with mock.patch.object(collect_nightly.subprocess, "run", side_effect=transient) as run, mock.patch.object(collect_nightly, "RETRY_SLEEP", slept.append):
            self.assertEqual(collect_nightly.gh_api("repos/o/r"), {"id": 1})
        self.assertEqual((run.call_count, slept), (3, [2, 4]))
        with mock.patch.object(collect_nightly.subprocess, "run", side_effect=sp.CalledProcessError(1, "gh", stderr=b"HTTP 404: Not Found")) as run, \
                mock.patch.object(collect_nightly, "RETRY_SLEEP", slept.append), self.assertRaises(sp.CalledProcessError):
            collect_nightly.gh_api("repos/o/r")
        self.assertEqual(run.call_count, 1, "a 404 is the answer, not a hiccup")
        with mock.patch.object(collect_nightly.subprocess, "run", side_effect=sp.CalledProcessError(1, "gh", stderr=b"HTTP 503")) as run, \
                mock.patch.object(collect_nightly, "RETRY_SLEEP", slept.append), self.assertRaises(sp.CalledProcessError):
            collect_nightly.gh_api("repos/o/r")
        self.assertEqual(run.call_count, 3, "three failures in a row give up")


class NeighboursTest(unittest.TestCase):
    def test_ginkgo_nanosecond_times_parse(self):
        self.assertEqual(parse_time("2026-10-22T01:41:39.484123456Z").microsecond, 484123)
        self.assertIsNone(parse_time(None))
        self.assertIsNone(parse_time("yesterday"))

    def test_concurrent_specs_on_other_processes_and_the_previous_one_here_are_neighbours(self):
        rep = report(
            it("target", "failed", process=3, start="2026-10-22T01:00:00Z", end="2026-10-22T01:10:00Z"),
            it("just before, same process", "passed", process=3, start="2026-10-22T00:50:00Z", end="2026-10-22T00:59:00Z"),
            it("long before, same process", "passed", process=3, start="2026-10-22T00:10:00Z", end="2026-10-22T00:20:00Z"),
            it("concurrent, other process", "passed", process=5, start="2026-10-22T01:02:00Z", end="2026-10-22T01:20:00Z"),
            it("briefly concurrent, other process", "passed", process=6, start="2026-10-22T00:55:00Z", end="2026-10-22T01:01:00Z"),
            it("later, other process", "passed", process=6, start="2026-10-22T01:30:00Z", end="2026-10-22T01:40:00Z"),
        )
        got = neighbours_of("Suite target", parse_report(rep)["specs"])
        self.assertEqual([(n["full_name"], n["ran"]) for n in got],
                         [("Suite concurrent, other process", "at the same time"),
                          ("Suite briefly concurrent, other process", "at the same time"),
                          ("Suite just before, same process", "just before, same process")])
        self.assertEqual(got[0]["overlap_seconds"], 480.0)

    def test_failures_carry_their_neighbours(self):
        rep = report(
            it("target", "failed", process=3, start="2026-10-22T01:00:00Z", end="2026-10-22T01:10:00Z"),
            it("neighbour", "passed", process=4, start="2026-10-22T01:05:00Z", end="2026-10-22T01:20:00Z"),
        )
        with mock.patch.object(collect_nightly, "gh_api", lambda path, binary=False: {"workflow_runs": [], "jobs": []}):
            with mock.patch.object(collect_nightly, "list_runs", lambda *a, **k: [{"run_id": 1, "url": "u", "created_at": "t", "head_sha": "s", "conclusion": "failure", "event": "schedule"}]):
                data = build("r", "w", 1, latest_report=rep)
        self.assertEqual(data["failures"][0]["neighbours"][0]["full_name"], "Suite neighbour")
        self.assertEqual(data["failures"][0]["container_specs"], ["Suite neighbour", "Suite target"], "every spec of the same container, for the rerun focus")


class NameTest(unittest.TestCase):
    def test_a_trailing_space_in_a_text_stays_in_the_name_as_ginkgo_joins_it(self):
        got = parse_report(report(it("cannot reach the endpoint unauthenticated ", "failed")))
        self.assertIn("Suite cannot reach the endpoint unauthenticated ", got["specs"])

    def test_a_duplicate_name_keeps_the_failing_state_and_is_reported(self):
        for order in (("failed", "passed"), ("passed", "failed")):
            got = parse_report(report(it("x", order[0]), it("x", order[1])))
            self.assertEqual(got["specs"]["Suite x"]["state"], "failed", order)
            self.assertEqual(got["duplicates"], ["Suite x"])
        self.assertEqual(parse_report(report(it("x", "passed"), it("y", "passed")))["duplicates"], [])

    def test_a_shared_name_is_warned_about_once_for_the_whole_history(self):
        err, warned = io.StringIO(), set()
        with contextlib.redirect_stderr(err):
            for _ in range(3):
                parse_report(report(it("x", "passed"), it("x", "passed")), warned=warned)
            parse_report(report(it("x", "passed"), it("x", "passed")))
        self.assertEqual(err.getvalue().count("::warning::"), 1, "once per name across the history, never without a warned set (a rerun report)")
        self.assertIn("two specs share the name Suite x; the history counts them as one spec", err.getvalue())

    def test_report_entries_reach_the_latest_run_only_as_redacted_tails(self):
        sp = it("x", "failed")
        sp["ReportEntries"] = [
            {"Name": "pods", "Value": {"Representation": "$ kubectl get pods\npassword=hunter2\n" + "l\n" * 5}},
            {"Name": "logs", "Value": {"AsJSON": json.dumps("2026-11-05T00:48:26Z INFO karpenter applying\n" * 1600 + "ignoring nodepool, not ready")}},
        ]
        got = parse_report(report(sp), entries=True)["specs"]["Suite x"]["report_entries"]
        self.assertEqual([e["name"] for e in got], ["pods", "logs"])
        self.assertIn("password=[redacted]", got[0]["text"])
        self.assertTrue(got[1]["text"].startswith("[... ") and got[1]["text"].endswith("ignoring nodepool, not ready"), "a long entry keeps its tail")
        self.assertLessEqual(len(got[1]["text"]), collect_nightly.MAX_SPEC_ENTRY_CHARS + 60)
        self.assertEqual(parse_report(report(sp))["specs"]["Suite x"]["report_entries"], [], "history reports carry no entries")

    def test_a_key_straddling_the_tail_cut_is_redacted_before_the_cut(self):
        pem = "-----BEGIN RSA PRIVATE KEY-----\n" + "\n".join(["MIIEowIBAAKCAQEAu7x9F2kq3L0p9Zc8Yt1vQw4nR6sB2dH7jK9mN0pL3qV5xW8yZ1aT4cE6gI8kM0o"] * 5) + "\n-----END RSA PRIVATE KEY-----\n"
        sp = it("x", "failed")
        sp["ReportEntries"] = [{"Name": "logs", "Value": {"Representation": "filler line\n" * 20 + pem + "after the key\n"}}]
        with mock.patch.object(collect_nightly, "MAX_SPEC_ENTRY_CHARS", 200):
            text = parse_report(report(sp), entries=True)["specs"]["Suite x"]["report_entries"][0]["text"]
        self.assertNotIn("PRIVATE KEY", text)
        self.assertNotIn("MIIEowIBAAKCAQEA", text, "the key's body is gone even where the BEGIN line fell before the cut")
        self.assertTrue(text.endswith("after the key\n"))

    def test_build_keeps_the_latest_run_s_entries_only_and_none_past_the_spec_cap(self):
        latest = it("x", "failed")
        latest["ReportEntries"] = [{"Name": "pods", "Value": {"Representation": "pod list of tonight"}}]
        older = it("x", "failed")
        older["ReportEntries"] = [{"Name": "pods", "Value": {"Representation": "pod list of last night"}}]
        runs = [{"run_id": 2, "url": "u2", "created_at": "t2", "head_sha": "s2", "conclusion": "failure", "event": "schedule"},
                {"run_id": 1, "url": "u1", "created_at": "t1", "head_sha": "s1", "conclusion": "failure", "event": "schedule"}]
        with mock.patch.object(collect_nightly, "gh_api", lambda path, binary=False: {"workflow_runs": [], "jobs": []}), \
                mock.patch.object(collect_nightly, "list_runs", lambda *a, **k: list(runs)), \
                mock.patch.object(collect_nightly, "download_report", lambda repo, run_id: report(older)):
            data = build("r", "w", 2, latest_report=report(latest))
        self.assertEqual(data["failures"][0]["report_entries"], [{"name": "pods", "text": "pod list of tonight"}], "the entries come from the latest run, never from the history")
        self.assertEqual(data["failures"][0]["history"], ["failed", "failed"])
        many = []
        for i in range(9):
            sp = it(f"spec {i}", "failed")
            sp["ReportEntries"] = [{"Name": "pods", "Value": {"Representation": "p"}}]
            many.append(sp)
        with mock.patch.object(collect_nightly, "gh_api", lambda path, binary=False: {"workflow_runs": [], "jobs": []}), \
                mock.patch.object(collect_nightly, "list_runs", lambda *a, **k: runs[:1]):
            data = build("r", "w", 1, latest_report=report(*many))
        self.assertEqual(len(data["failures"]), 9)
        self.assertEqual([f["report_entries"] for f in data["failures"]], [[]] * 9, "past the autopilot's spec cap the entries would only weigh down nightly.json")

    def test_a_spec_s_entries_share_one_budget_and_a_broken_nightly_keeps_none(self):
        self.assertEqual(collect_nightly.shares([10, 900, 3000], 1000), [333, 495, 495], "the short one uses 10 of its 333, the other two split what is left")
        self.assertEqual(collect_nightly.shares([10, 900], 1000), [500, 990])
        many = collect_nightly.shares([5000] * 30, 3750)
        self.assertEqual((sum(many), min(many)), (3750, 125), "the floor yields to the even split, so the shares never add up past the budget")
        self.assertEqual(collect_nightly.shares([5000] * 40, 20), [1] * 20 + [1] * 20, "a share is never 0, which would keep the whole text")
        self.assertEqual(collect_nightly.shares([], 1000), [])
        sp = it("x", "failed")
        sp["ReportEntries"] = [{"Name": "pods", "Value": {"Representation": "p" * 10}}, {"Name": "logs", "Value": {"Representation": "l\n" * 600}}]
        with mock.patch.object(collect_nightly, "MAX_SPEC_ENTRY_CHARS", 500):
            got = parse_report(report(sp), entries=True)["specs"]["Suite x"]["report_entries"]
        self.assertEqual(got[0]["text"], "p" * 10)
        self.assertLessEqual(len(got[1]["text"]), 490 + 60)
        def failures(n): return [{"full_name": f"S {i}", "report_entries": [{"name": "a", "text": "x"}]} for i in range(n)]
        self.assertEqual([f["report_entries"] for f in collect_nightly.trim_entries(failures(9))], [[]] * 9)
        self.assertEqual(collect_nightly.trim_entries(failures(8))[0]["report_entries"], [{"name": "a", "text": "x"}])


class LostDownloadTest(unittest.TestCase):
    def test_a_damaged_artifact_is_one_no_report_slot(self):
        runs = [{"run_id": i, "url": "u", "created_at": f"2026-10-2{i}T00:00:00Z", "head_sha": "s", "conclusion": "failure", "event": "schedule"} for i in (3, 2, 1)]
        errors = {2: zipfile.BadZipFile("truncated"), 1: KeyError("report.json")}

        def fake_download(repo, run_id):
            if run_id in errors:
                raise errors[run_id]
            return report(it("x", "failed"))

        with mock.patch.object(collect_nightly, "list_runs", lambda *a, **k: runs), \
             mock.patch.object(collect_nightly, "download_report", fake_download), \
             mock.patch.object(collect_nightly, "run_jobs", lambda *a: []):
            data = build("r", "w", 3)
        self.assertEqual(data["failures"][0]["history"], ["failed", "no-report", "no-report"])

    def test_a_lost_history_download_is_one_no_report_slot(self):
        runs = [{"run_id": i, "url": "u", "created_at": f"2026-10-2{i}T00:00:00Z", "head_sha": "s", "conclusion": "failure", "event": "schedule"} for i in (3, 2, 1)]

        def fake_download(repo, run_id):
            if run_id == 2:
                raise subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 502")
            return report(it("x", "failed" if run_id == 3 else "passed"))

        with mock.patch.object(collect_nightly, "list_runs", lambda *a, **k: runs), \
             mock.patch.object(collect_nightly, "download_report", fake_download), \
             mock.patch.object(collect_nightly, "run_jobs", lambda *a: []):
            data = build("r", "w", 3)
        self.assertEqual(data["failures"][0]["history"], ["failed", "no-report", "passed"])
        self.assertEqual([w["report_found"] for w in data["window"]], [True, False, True])


class DownloadReportTest(unittest.TestCase):
    def test_the_report_artifact_is_the_repositorys_setting(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("report.json", json.dumps(report(it("x", "passed"))))
        asked = []

        def fake_api(path, binary=False):
            if path.endswith("/actions/runs/5/artifacts?per_page=100"):
                return {"artifacts": [{"id": 2, "name": "ginkgo-report", "expired": False}, {"id": 4, "name": "oss-ginkgo-report", "expired": False}]}
            asked.append(path)
            return buf.getvalue()
        with mock.patch.object(collect_nightly, "gh_api", fake_api), mock.patch.dict(os.environ, {"FLAKE_AUTOPILOT_REPORT_ARTIFACT": "oss-ginkgo-report"}, clear=False):
            collect_nightly.download_report("r", 5)
        self.assertEqual(asked, ["repos/r/actions/artifacts/4/zip"], "the OSS suite's artifact, not the default")

    def test_the_platform_image_is_the_sidecar_next_to_the_report_when_the_nightly_records_one(self):
        digest = "ghcr.io/loft-sh/vcluster-platform@sha256:" + "b" * 64
        with_it, without = io.BytesIO(), io.BytesIO()
        with zipfile.ZipFile(with_it, "w") as zf:
            zf.writestr("report.json", "[]")
            zf.writestr("platform-image", digest + "\n")
        with zipfile.ZipFile(without, "w") as zf:
            zf.writestr("report.json", "[]")
        blobs = {7: with_it.getvalue(), 8: without.getvalue()}

        def fake_api(path, binary=False):
            if path.endswith("/artifacts?per_page=100"):
                run = int(path.split("/runs/")[1].split("/")[0])
                return {"artifacts": [{"id": run, "name": "ginkgo-report", "expired": False}]} if run in blobs else {"artifacts": []}
            return blobs[int(path.split("/artifacts/")[1].split("/")[0])]
        with mock.patch.object(collect_nightly, "gh_api", fake_api):
            self.assertEqual(collect_nightly.download_platform_image("r", 7), digest)
            self.assertEqual(collect_nightly.download_platform_image("r", 8), "", "loft-enterprise's nightly records none")
            self.assertEqual(collect_nightly.download_platform_image("r", 9), "", "no artifact, no image")
            self.assertEqual(collect_nightly.platform_image_of("r", 7), "", "nothing read along with a report yet")
            collect_nightly.download_report("r", 7)
            collect_nightly.download_report("r", 8)
        self.assertEqual((collect_nightly.platform_image_of("r", 7), collect_nightly.platform_image_of("r", 8)), (digest, ""),
                         "the nightly is downloaded once: the sidecar is read along with the report")

    def test_reads_report_json_from_the_unexpired_artifact_zip(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            zf.writestr("report.json", json.dumps(report(it("x", "passed"))))

        def fake_api(path, binary=False):
            if path.endswith("/actions/runs/5/artifacts?per_page=100"):
                return {"artifacts": [{"id": 1, "name": "ginkgo-report", "expired": True},
                                      {"id": 2, "name": "ginkgo-report", "expired": False},
                                      {"id": 3, "name": "other", "expired": False}]}
            self.assertEqual((path, binary), ("repos/r/actions/artifacts/2/zip", True))
            return buf.getvalue()

        with mock.patch.object(collect_nightly, "gh_api", fake_api):
            got = collect_nightly.download_report("r", 5)
        self.assertEqual(got[0]["SpecReports"][0]["State"], "passed")

    def test_no_live_artifact_gives_none(self):
        expired = {"artifacts": [{"id": 1, "name": "ginkgo-report", "expired": True}]}
        with mock.patch.object(collect_nightly, "gh_api", lambda path, binary=False: expired):
            self.assertIsNone(collect_nightly.download_report("r", 5))


class ReleaseRunTest(unittest.TestCase):
    RELEASE = {"ref": "v5.0.0-rc.7", "branch": "release-5.0", "forked_at": "2026-11-03T20:55:01Z"}

    def test_the_release_carries_its_ref_its_branch_and_when_the_branch_left_main(self):
        def api(path, binary=False):
            self.assertEqual(path, "repos/loft-sh/loft-enterprise/compare/main...release-5.0")
            return {"merge_base_commit": {"sha": "c372b602c3", "commit": {"committer": {"date": "2026-11-03T20:55:01Z"}}}}
        with mock.patch.object(collect_nightly, "gh_api", api):
            self.assertEqual(collect_nightly.release_run("loft-sh/loft-enterprise", "v5.0.0-rc.7", "release-5.0"), self.RELEASE)

    def test_a_failed_read_leaves_the_fork_date_empty_and_warns(self):
        def api(path, binary=False):
            raise subprocess.CalledProcessError(1, "gh")
        err = io.StringIO()
        with mock.patch.object(collect_nightly, "gh_api", api), contextlib.redirect_stderr(err):
            release = collect_nightly.release_run("loft-sh/loft-enterprise", "release-5.0", "release-5.0")
        self.assertEqual(release, {"ref": "release-5.0", "branch": "release-5.0", "forked_at": ""})
        self.assertIn("::warning::could not read where release-5.0 left main", err.getvalue())

    def test_the_script_hands_the_release_to_the_build_and_a_run_on_main_has_none(self):
        seen = []

        def fake_build(repo, workflow, count, run_id=None, latest_report=None, release=None, latest_platform_image=""):
            seen.append(release)
            return {"failures": []}
        with tempfile.TemporaryDirectory() as d, mock.patch.object(collect_nightly, "build", fake_build), \
                mock.patch.object(collect_nightly, "release_run", lambda repo, ref, branch: {"ref": ref, "branch": branch, "forked_at": "t"}), \
                contextlib.redirect_stderr(io.StringIO()):
            out = os.path.join(d, "nightly.json")
            for extra in (["--release-ref", "v5.0.0-rc.7", "--release-branch", "release-5.0"], ["--release-ref", "main", "--release-branch", ""], []):
                with mock.patch.object(sys, "argv", ["collect_nightly.py", "--run-id", "500", "--out", out, *extra]):
                    collect_nightly.main()
        self.assertEqual(seen, [{"ref": "v5.0.0-rc.7", "branch": "release-5.0", "forked_at": "t"}, None, None],
                         "the workflow passes the ref of every run; only a release branch makes it a release run")

    def test_the_script_reads_the_platform_image_beside_the_report_it_was_handed(self):
        seen = []

        def fake_build(repo, workflow, count, run_id=None, latest_report=None, release=None, latest_platform_image=""):
            seen.append(latest_platform_image)
            return {"failures": []}
        digest = "ghcr.io/loft-sh/vcluster-platform@sha256:" + "a" * 64
        with tempfile.TemporaryDirectory() as d, mock.patch.object(collect_nightly, "build", fake_build), \
                contextlib.redirect_stderr(io.StringIO()):
            report_path = os.path.join(d, "report.json")
            with open(report_path, "w") as f:
                json.dump({"SuiteSucceeded": False, "SpecReports": []}, f)
            argv = ["collect_nightly.py", "--run-id", "500", "--latest-report", report_path, "--out", os.path.join(d, "nightly.json")]
            with mock.patch.object(sys, "argv", argv):
                collect_nightly.main()
            with open(os.path.join(d, "platform-image"), "w") as f:
                f.write(digest + "\n")
            with mock.patch.object(sys, "argv", argv):
                collect_nightly.main()
        self.assertEqual(seen, ["", digest], "the nightly workflow fetches the artifact and hands the report in, so the collector "
                                            "never downloads the artifact that holds the image; it reads the file next to the report")


class BuildWithRunIdTest(unittest.TestCase):
    """--run-id classifies that run against the scheduled runs created before it."""

    def api_run(self, run_id, created, event="schedule", conclusion="failure"):
        return {"id": run_id, "html_url": f"https://x/runs/{run_id}", "created_at": created,
                "head_sha": f"sha{run_id}", "conclusion": conclusion, "event": event}

    def test_the_image_beside_the_handed_report_is_the_target_run_s(self):
        target = self.api_run(500, "2026-10-27T00:00:00Z", event="workflow_dispatch")

        def fake_api(path, binary=False):
            if path.endswith("/actions/runs/500"):
                return target
            if "/workflows/" in path:
                return {"workflow_runs": []}
            if path.endswith("/jobs?per_page=100"):
                return {"jobs": []}
            raise AssertionError(path)
        digest = "ghcr.io/loft-sh/vcluster-platform@sha256:" + "b" * 64
        with mock.patch.object(collect_nightly, "gh_api", fake_api), \
             mock.patch.object(collect_nightly, "download_report", lambda repo, run_id: self.fail("the report was handed in")):
            pro = build("loft-sh/vcluster-pro", "e2e-nightly.yaml", 3, run_id="500", latest_report=report(it("x", "failed")), latest_platform_image=digest)
            le = build("loft-sh/loft-enterprise", "e2e-ginkgo-nightly.yaml", 3, run_id="500", latest_report=report(it("x", "failed")))
        self.assertEqual((pro["latest_run"]["platform_image"], le["latest_run"]["platform_image"]), (digest, ""),
                         "the reruns and the verification get the digest the nightly tested; a nightly that records none hands them nothing")

    def test_target_first_then_older_scheduled_runs_and_latest_report_reused(self):
        target = self.api_run(500, "2026-10-27T00:00:00Z", event="workflow_dispatch")
        scheduled = [self.api_run(600, "2026-10-28T00:00:00Z"), self.api_run(400, "2026-10-26T00:00:00Z"),
                     self.api_run(300, "2026-10-25T00:00:00Z")]
        reports = {
            400: report(it("x", "passed")),
            300: report(it("x", "failed")),
        }
        downloaded = []

        def fake_api(path, binary=False):
            if path.endswith("/actions/runs/500"):
                return target
            if "/workflows/" in path:
                # The API applies the created filter; the fake does the same so the window must come from it.
                before = path.split("created=<", 1)[1]
                return {"workflow_runs": [r for r in scheduled if r["created_at"] < before]}
            if path.endswith("/jobs?per_page=100"):
                return {"jobs": []}
            raise AssertionError(path)

        def fake_download(repo, run_id):
            downloaded.append(run_id)
            return reports.get(run_id)

        with mock.patch.object(collect_nightly, "gh_api", fake_api), \
             mock.patch.object(collect_nightly, "download_report", fake_download):
            data = build("loft-sh/loft-enterprise", "e2e-ginkgo-nightly.yaml", 3, run_id="500",
                         latest_report=report(it("x", "failed")))

        self.assertEqual([w["run_id"] for w in data["window"]], [500, 400, 300])
        self.assertEqual(downloaded, [400, 300], "the target's report came from --latest-report")
        self.assertEqual(data["latest_run"]["event"], "workflow_dispatch")
        self.assertNotIn("release", data["latest_run"])

        release = {"ref": "v5.0.0-rc.7", "branch": "release-5.0", "forked_at": "2026-10-20T00:00:00Z"}
        with mock.patch.object(collect_nightly, "gh_api", fake_api), \
             mock.patch.object(collect_nightly, "download_report", fake_download):
            data = build("loft-sh/loft-enterprise", "e2e-ginkgo-nightly.yaml", 3, run_id="500",
                         latest_report=report(it("x", "failed")), release=release)
        self.assertEqual(data["latest_run"]["release"], release, "the selection and the report read it from the run")
        self.assertEqual([w["run_id"] for w in data["window"]], [500, 400, 300], "a release run is set against main's nightlies before it")
        self.assertEqual(data["failures"][0]["history"], ["failed", "passed", "failed"])
        failure = data["failures"][0]
        self.assertEqual(failure["history"], ["failed", "passed", "failed"])
        self.assertEqual(failure["category"], "flaky")
        self.assertEqual(failure["last_pass_before_streak"]["run_id"], 400)


if __name__ == "__main__":
    unittest.main()
