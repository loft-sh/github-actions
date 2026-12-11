import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))

import known_issues  # noqa: E402
import verify_fix  # noqa: E402
from known_issues import (MAX_COMMENT, MAX_TEXT, bot_prs, build, flags_of, keys_for, linear_issues, lookup,  # noqa: E402
                          message_keys, write_summary)
from select_groups import MESSAGE_LIMIT, names_spec, spec_for_agent  # noqa: E402

REPO = "loft-sh/loft-enterprise"
FLEET = "Fleet Observability Grafana Integration bounds a tenant's metrics queries to what the tenant can see"
FLEET_LEAF = "bounds a tenant's metrics queries to what the tenant can see"
SEARCH_LEAF = "bounds a tenant s metrics queries to what the tenant can see"
FLEET_MESSAGE = ("Timed out after 301.141s.\nThe function passed to Eventually failed at /home/runner/work/loft-enterprise/loft-enterprise/"
                 "e2e/test_integrations/test_fleet_observability.go:1404 with:\nquery refused: forbidden: forbidden\nExpected\n    <int>: 403\nto equal\n    <int>: 200")
ARGO_MESSAGE = ("Failed after 2.294s.\nThe function passed to Consistently failed at /home/runner/work/loft-enterprise/loft-enterprise/"
                "e2e/test_integrations/test_argocd_v2.go:1164 with:\napp in error after platform restart: failed to get API group resources: "
                "unable to retrieve the complete list of server APIs: management.loft.sh/v1: the server is currently unable to handle the request\n"
                "Expected\n    <v1.ConditionSeverity>: Error\nnot to equal\n    <v1.ConditionSeverity>: Error")
SPEC = {"full_name": FLEET, "leaf": FLEET_LEAF, "file": "e2e/test_integrations/test_fleet_observability.go", "line": 385,
        "failure_message": FLEET_MESSAGE}
UNCLEAR_LINE = "Filed by the flake fixer bot. It could not decide whether this is a flaky test or a product bug. No PR was opened."
BUG_LINE = "Filed by the flake fixer bot. It investigated this nightly failure and believes it is a product bug, not a flaky test. No PR was opened."


def node(identifier, title, description, state="Triage", state_type="triage", team="ENGAPPS", labels=(), updated="2026-11-13T02:36:36Z", comments=()):
    return {"identifier": identifier, "title": title, "url": f"https://linear.app/loft/issue/{identifier}/x", "description": description,
            "createdAt": "2026-11-13T02:36:36Z", "updatedAt": updated, "state": {"name": state, "type": state_type}, "team": {"key": team},
            "labels": {"nodes": [{"name": lab} for lab in labels]}, "assignee": None,
            "comments": {"nodes": [{"body": c, "createdAt": "2026-11-20T00:00:00Z", "user": {"displayName": "piotr"}} for c in comments]}}


BOT_TICKET = node("ENGAPPS-1221", "Flake fixer: Fleet observability refuses a tenant admin its own instance metrics for five minutes",
                  UNCLEAR_LINE + f"\n\n**Spec:** `{FLEET}`, `e2e/test_integrations/test_fleet_observability.go:385`.", labels=("flake-autopilot",),
                  comments=("one", "two", "three", "four"))
PIOTR_TICKET = node("ENGPLAT-1487", "loft-enterprise nightly: fleet observability tenant metrics query returns 403 intermittently",
                    "Failing spec: `test_fleet_observability.go:573`. Error: \"query refused: forbidden: forbidden\".", team="ENGPLAT",
                    updated="2026-11-23T09:29:05Z")
CLOSED_BUG = node("ENGPLAT-1334", "fix: a tenant admin can query other tenants' metrics through grafana datasources",
                  "mentions test_fleet_observability.go and password=hunter2 in a config", state="Released", state_type="completed",
                  team="ENGPLAT", labels=("kind-bug",))


def fake_query(by_term):
    calls = []

    def query(token, gql, variables):
        calls.append(variables["term"])
        answer = by_term.get(variables["term"], [])
        if isinstance(answer, Exception):
            raise answer
        return {"issues": {"nodes": answer}}
    query.calls = calls
    return query


def pr_item(number, body, state="open", merged=None, author="vcluster-qa-bot[bot]", draft=False, created="2026-11-22T02:48:04Z"):
    return {"number": number, "html_url": f"https://github.com/{REPO}/pull/{number}", "title": f"test(e2e): pr {number}", "state": state,
            "draft": draft, "user": {"login": author}, "pull_request": {"merged_at": merged}, "created_at": created,
            "closed_at": "2026-11-23T19:00:54Z" if state == "closed" else None, "body": body}


BODY_9652 = (f"Opened by the flake fixer bot after nightly run [1](u).\n\n## Spec\n`{FLEET}`\n`e2e/test_integrations/test_fleet_observability.go:385`\n\n"
             "## Root cause\nThe admin queries before RBAC allows it.\n\n## Change\n- one step that polls the review\n\n## Not masking\nNo assertion changed.\n")
BODY_9653 = ("## Spec\n`Fleet Observability Grafana Integration deploys the Prometheus backend service and its self-signed mTLS secret`\n"
             "`e2e/test_integrations/test_fleet_observability.go:180`\n\n## Root cause\nStale conditions.\n\n## Change\n- a refresh request\n")
BODY_HUMAN = "Fixes the wait in e2e/test_integrations/test_fleet_observability.go after the key is issued."


def fake_api(search, reviews=None, comments=None):
    calls = []

    def api(path, binary=False):
        calls.append(path)
        if path.startswith("search/issues"):
            term = urllib.parse.unquote(path.split("q=", 1)[1]).split('"')[1]
            answer = search.get(term, [])
            if isinstance(answer, Exception):
                raise answer
            return {"items": answer}
        if "/reviews" in path:
            return (reviews or {}).get(int(path.split("/pulls/")[1].split("/")[0]), [])
        if "/comments" in path:
            return (comments or {}).get(int(path.split("/issues/")[1].split("/")[0]), [])
        raise AssertionError(path)
    api.calls = calls
    return api


class BotLoginTest(unittest.TestCase):
    def test_a_search_hit_is_the_bots_only_on_its_exact_login(self):
        pass
        light = lambda login: known_issues.pr_light({"number": 1, "user": {"login": login}, "state": "open", "html_url": "u", "title": "t"}, set())  # noqa: E731
        self.assertEqual([light(login)["bot"] for login in ("vcluster-qa-bot[bot]", "app/vcluster-qa-bot", "vcluster-qa-bot", "vcluster-qa-bot-fan", "anvesh-loft")], [True, True, False, False, False],
                         "the bare name is a different GitHub login, not the app")


class LinearClientTest(unittest.TestCase):
    def test_the_query_spans_every_team_and_state_and_matches_title_or_description(self):
        q = known_issues.ISSUES_QUERY
        self.assertIn("includeArchived: true", q)
        self.assertIn("title: {containsIgnoreCase: $term}", q)
        self.assertIn("description: {containsIgnoreCase: $term}", q)
        self.assertNotIn("team", q.split("filter:")[1].split(")")[0], "no team filter: other teams file tickets for the same failures")
        self.assertNotIn("state", q.split("filter:")[1].split(")")[0], "no state filter: a closed or canceled ticket is history the fixer needs")

    def test_the_token_goes_in_the_header_the_way_linear_wants_it(self):
        self.assertEqual(known_issues.auth_header("lin_api_abc"), "lin_api_abc", "a personal key is sent raw")
        self.assertEqual(known_issues.auth_header("lin_oauth_abc"), "Bearer lin_oauth_abc", "an app token is a bearer")

    def test_linear_query_posts_the_query_and_raises_on_a_graphql_error(self):
        seen = {}

        def urlopen(req, timeout=0):
            seen["url"], seen["auth"], seen["body"] = req.full_url, req.get_header("Authorization"), json.loads(req.data)
            return io.BytesIO(json.dumps({"data": {"issues": {"nodes": []}}}).encode())
        with mock.patch.object(known_issues.urllib.request, "urlopen", urlopen):
            data = known_issues.linear_query("lin_api_abc", known_issues.ISSUES_QUERY, {"term": "x", "first": 5})
        self.assertEqual((data, seen["url"], seen["auth"], seen["body"]["variables"]), ({"issues": {"nodes": []}}, known_issues.LINEAR_API, "lin_api_abc", {"term": "x", "first": 5}))
        with mock.patch.object(known_issues.urllib.request, "urlopen", lambda req, timeout=0: io.BytesIO(json.dumps({"errors": [{"message": "no access"}]}).encode())):
            with self.assertRaisesRegex(RuntimeError, "Linear: no access"):
                known_issues.linear_query("lin_api_abc", known_issues.ISSUES_QUERY, {})


class KeysTest(unittest.TestCase):
    def test_message_keys_skip_the_gomega_wrapping_and_keep_the_error_line(self):
        self.assertEqual(message_keys(FLEET_MESSAGE), ["query refused: forbidden: forbidden"], "the last clause is too short to stand alone")
        keys = message_keys(ARGO_MESSAGE)
        self.assertEqual(keys[0], "app in error after platform restart: failed to get API group resources: unable", "cut at a word")
        self.assertEqual(keys[1], "the server is currently unable to handle the request")
        self.assertEqual(message_keys("Timed out after 300.001s.\nExpected\n    <bool>: false\nto be true"), [])
        self.assertEqual(message_keys(""), [])

    def test_keys_for_a_spec_are_its_leaf_its_file_and_its_error(self):
        self.assertEqual(keys_for(SPEC), [("name", FLEET_LEAF), ("file", "test_fleet_observability.go"), ("message", "query refused: forbidden: forbidden")])
        short = dict(SPEC, leaf="works", full_name="Access Agentless VCI works")
        self.assertEqual(keys_for(short)[0], ("name", "Access Agentless VCI works"), "a short leaf would match everything")
        self.assertEqual(keys_for({"full_name": "X y z long enough"}), [("name", "X y z long enough")])


class LinearTest(unittest.TestCase):
    def test_issues_found_by_several_keys_are_one_entry_with_every_key_and_the_ones_that_matter_first(self):
        query = fake_query({FLEET_LEAF: [BOT_TICKET], "test_fleet_observability.go": [CLOSED_BUG, PIOTR_TICKET, BOT_TICKET],
                            "query refused: forbidden: forbidden": [PIOTR_TICKET]})
        issues, errors = linear_issues("tok", keys_for(SPEC), query)
        self.assertEqual(errors, [])
        self.assertEqual(query.calls, [FLEET_LEAF, "test_fleet_observability.go", "query refused: forbidden: forbidden"])
        self.assertEqual([i["id"] for i in issues], ["ENGAPPS-1221", "ENGPLAT-1487", "ENGPLAT-1334"])
        bot, piotr, closed = issues
        self.assertEqual(bot["matched"], ["file", "name"])
        self.assertEqual((bot["kind"], bot["open"], bot["team"], bot["state"]), ("unclear", True, "ENGAPPS", "Triage"))
        self.assertEqual(piotr["matched"], ["file", "message"])
        self.assertEqual((piotr["kind"], piotr["open"]), ("other", True))
        self.assertEqual((closed["kind"], closed["open"], closed["state"]), ("bug", False, "Released"))
        self.assertEqual([c["text"] for c in bot["comments"]], ["two", "three", "four"], "the last three comments")
        self.assertNotIn("hunter2", json.dumps(issues), "secrets in a description are redacted")

    def test_the_kind_of_a_ticket_comes_from_its_label_the_bot_line_or_a_flaky_title(self):
        labelled = node("ENGQA-2", "fleet observability 403 again", "d", labels=("e2e-flake",))
        titled = node("ENGQA-3", "Flaky test in fleet observability", "d")
        plain = node("ENGQA-4", "fleet observability 403", "d")
        bot_bug = node("ENGAPPS-5", "Flake fixer: x", BUG_LINE)
        issues, _ = linear_issues("tok", [("name", FLEET_LEAF)], fake_query({FLEET_LEAF: [labelled, titled, plain, bot_bug]}))
        self.assertEqual({i["id"]: i["kind"] for i in issues}, {"ENGQA-2": "flake", "ENGQA-3": "flake", "ENGQA-4": "other", "ENGAPPS-5": "bug"})

    def test_a_ticket_in_backlog_or_todo_is_open_and_one_canceled_or_done_is_not(self):
        nodes = [node(f"ENGQA-{i}", "x", "d", state=name, state_type=kind) for i, (name, kind) in
                 enumerate((("Backlog", "backlog"), ("Todo", "unstarted"), ("In Progress", "started"), ("Canceled", "canceled"), ("Released", "completed")))]
        issues, _ = linear_issues("tok", [("name", FLEET_LEAF)], fake_query({FLEET_LEAF: nodes}))
        self.assertEqual({i["state"]: i["open"] for i in issues}, {"Backlog": True, "Todo": True, "In Progress": True, "Canceled": False, "Released": False})

    def test_a_hit_on_the_leaf_alone_is_leaf_not_name_so_a_sibling_with_the_same_it_text_stays_context(self):
        mysql = {"full_name": "Audit MySQL identity records the actor", "leaf": "records the actor", "file": "e2e/test_features/audit/mysql_identity.go"}
        postgres = {"full_name": "Audit Postgres identity records the actor", "leaf": "records the actor", "file": "e2e/test_features/audit/postgres_identity.go"}
        ticket = node("ENGCP-9", "Audit MySQL identity records the actor fails", "`Audit MySQL identity records the actor`, mysql_identity.go:194", labels=("kind-bug",))
        query = fake_query({"records the actor": [ticket], "mysql_identity.go": [ticket], "postgres_identity.go": []})
        mine = lookup(REPO, mysql, "tok", query=query, api=fake_api({}))
        other = lookup(REPO, postgres, "tok", query=query, api=fake_api({}))
        self.assertEqual((mine["issues"][0]["matched"], mine["flags"]["open_issue"], mine["flags"]["product_bug_open"]), (["file", "name"], "ENGCP-9", True))
        self.assertEqual((other["issues"][0]["matched"], other["flags"]), (["leaf"], {"product_bug_open": False, "unclear_open": False}),
                         "the same It text in another file: the MySQL ticket is not the Postgres spec's")
        human = node("ENGQA-8", "records the actor flakes", "the It `records the actor` in postgres_identity.go times out")
        query = fake_query({"records the actor": [human], "mysql_identity.go": [], "postgres_identity.go": [human]})
        leafy = lookup(REPO, postgres, "tok", query=query, api=fake_api({}))
        self.assertEqual((leafy["issues"][0]["matched"], leafy["flags"]), (["file", "leaf"], {"product_bug_open": False, "unclear_open": False}),
                         "the leaf and the file is context: two specs in one file can share an It text")
        longer = {"full_name": "Audit MySQL identity records the actor with proper authentication", "leaf": "records the actor with proper authentication", "file": mysql["file"]}
        both = node("ENGCP-10", "x", f"`{longer['full_name']}` fails")
        query = fake_query({"records the actor": [both], "records the actor with proper authentication": [both], "mysql_identity.go": [both]})
        self.assertEqual(lookup(REPO, mysql, "tok", query=query, api=fake_api({}))["issues"][0]["matched"], ["file", "leaf"],
                         "a name that is only the start of the ticket's spec name is not a name match")
        self.assertEqual(lookup(REPO, longer, "tok", query=query, api=fake_api({}))["issues"][0]["matched"], ["file", "name"])

    def test_the_specs_own_open_bug_stays_in_the_list_when_newer_file_hits_would_push_it_out(self):
        bug = node("ENGCP-900", "Deletion leaves the pod behind", "query refused: forbidden: forbidden after the key is issued", team="ENGCP",
                   labels=("kind-bug",), updated="2026-11-01T00:00:00Z")
        newer = [node(f"ENGPLAT-{n}", f"fleet observability nit {n}", "touches the file", team="ENGPLAT", updated=f"2026-11-2{n}T00:00:00Z") for n in range(5)]
        keys = keys_for(SPEC)
        by_term = {term: [] for _, term in keys}
        by_term[next(t for k, t in keys if k == "file")] = newer + [bug]
        by_term[next(t for k, t in keys if k == "message")] = [bug]
        issues, errors = linear_issues("t", keys, fake_query(by_term), FLEET)
        self.assertEqual((errors, len(issues)), ([], known_issues.MAX_ISSUES))
        self.assertEqual((issues[0]["id"], issues[0]["matched"]), ("ENGCP-900", ["file", "message"]),
                         "the spec's own open bug comes before five newer tickets that only share the file, so the cap never drops the issue a flag points at")
        self.assertEqual(flags_of(issues, []), {"product_bug_open": True, "unclear_open": False, "open_issue": "ENGCP-900"})

    def test_the_issues_the_flags_come_from_survive_the_cap_whatever_outranks_them(self):
        bug = node("ENGCP-900", "Deletion leaves the pod behind", "query refused: forbidden: forbidden after the key is issued", team="ENGCP",
                   labels=("kind-bug",), updated="2026-11-01T00:00:00Z")
        flakes = [node(f"ENGQA-{n}", f"e2e flake {n}: `{FLEET}`", "flaky", team="ENGQA", updated=f"2026-11-2{n}T00:00:00Z") for n in range(5)]
        keys = keys_for(SPEC)
        by_term = {term: [] for _, term in keys}
        by_term[next(t for k, t in keys if k == "name")] = flakes
        by_term[next(t for k, t in keys if k == "file")] = [bug]
        by_term[next(t for k, t in keys if k == "message")] = [bug]
        issues, _ = linear_issues("t", keys, fake_query(by_term), FLEET)
        self.assertEqual(len(issues), known_issues.MAX_ISSUES)
        self.assertEqual([i["id"] for i in issues], ["ENGQA-4", "ENGCP-900", "ENGQA-3", "ENGQA-2", "ENGQA-1"],
                         "five own name-matched flake tickets outrank the own bug found by file and error, and the bug still makes the list")
        self.assertEqual(flags_of(issues, []), {"product_bug_open": True, "unclear_open": False, "open_issue": "ENGQA-4"})

    def test_a_ticket_that_names_the_spec_the_way_ginkgo_prints_it_is_the_specs_own(self):
        full = "Virtual Cluster Instance sleep mode Creates a virtual cluster instance and validates sleep and wakeup functionality"
        leaf = "Creates a virtual cluster instance and validates sleep and wakeup functionality"
        arrow = node("ENGCP-700", "sleep mode wakeup leaves the pod", "Spec `Virtual Cluster Instance sleep mode` → `[It] " + leaf + "` fails at "
                     "`e2e/test_virtualclusterinstance_2/virtualclusterinstance/sleepmode.go:91`", team="ENGCP", labels=("kind-bug",))
        printed = node("ENGCP-701", "sleep mode wakeup leaves the pod", "```\n• [FAILED] [90.186 seconds]\n" + full.replace(" Creates", " [It] Creates")
                       + "\n/home/runner/work/loft-enterprise/loft-enterprise/e2e/test_virtualclusterinstance_2/virtualclusterinstance/sleepmode.go:91\n```", team="ENGCP", labels=("kind-bug",))
        sibling = node("ENGCP-702", "another sleep mode spec", "Spec `Virtual Cluster Instance sleep mode` → `[It] " + leaf + " with a proxy` fails", team="ENGCP", labels=("kind-bug",))
        issues, _ = linear_issues("t", [("name", leaf)], fake_query({leaf: [arrow, printed, sibling]}), full)
        self.assertEqual({i["id"]: i["matched"] for i in issues}, {"ENGCP-700": ["name"], "ENGCP-701": ["name"], "ENGCP-702": ["leaf"]},
                         "the arrow form and the report's own line name the spec; a longer sibling does not")
        self.assertEqual(flags_of(issues, []), {"product_bug_open": True, "unclear_open": False, "open_issue": "ENGCP-700"})
        self.assertTrue(names_spec("fails in `A b` -> `[It] c d`", "A b c d"))
        self.assertTrue(names_spec("A b [BeforeAll] c d\n", "A b c d"))
        self.assertFalse(names_spec("A b c d e", "A b c d"))

    def test_an_issue_found_by_the_file_or_the_error_that_names_the_spec_is_its_own(self):
        keys = keys_for(SPEC)
        by_term = {term: [] for _, term in keys}
        by_term[next(t for k, t in keys if k == "message")] = [BOT_TICKET]  # the name search returned nothing; the error found it
        issues, _ = linear_issues("t", keys, fake_query(by_term), FLEET)
        self.assertEqual([(i["id"], i["matched"]) for i in issues], [("ENGAPPS-1221", ["message", "name"])], "the ticket names the whole spec, whatever key found it")
        self.assertEqual(flags_of(issues, []).get("open_issue"), "ENGAPPS-1221")

    def test_the_ticket_a_person_started_the_run_from_is_the_request_not_an_issue_that_tracks_the_spec(self):
        mine = node("ENGQA-1174", f"Flaky: {FLEET}", f"`{FLEET}` failed in the nightly.", state="Backlog", state_type="backlog", team="ENGQA", labels=("kind-bug", "e2e-flake"))
        query = fake_query({SEARCH_LEAF: [mine, BOT_TICKET]})
        found, _ = linear_issues("tok", [("name", SEARCH_LEAF)], query, FLEET)
        self.assertEqual((flags_of(found, [])["product_bug_open"], flags_of(found, [])["open_issue"]), (True, "ENGQA-1174"),
                         "a flaky-test ticket carries kind-bug, so without more it reads as an open product bug and the fixer writes no fix")
        for asked in ("ENGQA-1174", "engqa-1174"):
            found, _ = linear_issues("tok", [("name", SEARCH_LEAF)], query, FLEET, asked)
            self.assertEqual([i["id"] for i in found], ["ENGAPPS-1221"], "the asking ticket is left out, another issue for the spec stays")
            flags = flags_of(found, [])
            self.assertEqual((flags["product_bug_open"], flags["unclear_open"], flags["open_issue"]), (False, True, "ENGAPPS-1221"))
        other_bug = node("ENGPLAT-2000", "Tenant metrics query refused", f"`{FLEET}` fails with 403.", team="ENGPLAT", labels=("kind-bug",))
        found, _ = linear_issues("tok", [("name", SEARCH_LEAF)], fake_query({SEARCH_LEAF: [mine, other_bug]}), FLEET, "ENGQA-1174")
        self.assertEqual(([i["id"] for i in found], flags_of(found, [])["product_bug_open"], flags_of(found, [])["open_issue"]), (["ENGPLAT-2000"], True, "ENGPLAT-2000"),
                         "another open product bug for the same test still stops a test fix, only the asking ticket is left out")
        known = build(REPO, [{"label": "a", "specs": [SPEC]}], "tok", fake_query({FLEET_LEAF: [mine], SEARCH_LEAF: [mine]}), fake_api({}), asked="ENGQA-1174")
        self.assertEqual((known["specs"][FLEET]["issues"], known["specs"][FLEET]["flags"]["product_bug_open"]), ([], False))
        self.assertNotIn("open_issue", known["specs"][FLEET]["flags"])

    def test_a_bug_ticket_outranks_an_unclear_one_and_a_closed_one_comes_last(self):
        bug = node("ENGPLAT-9", "x", BUG_LINE + f" `{FLEET}`", updated="2026-10-01T00:00:00Z")
        newer_other = node("ENGQA-7", "x", f"`{FLEET}`", updated="2026-11-23T00:00:00Z")
        closed_bug = node("ENGPLAT-8", "x", BUG_LINE + f" `{FLEET}`", state="Canceled", state_type="canceled", updated="2026-11-24T00:00:00Z")
        issues, _ = linear_issues("tok", [("name", FLEET_LEAF)], fake_query({FLEET_LEAF: [newer_other, closed_bug, bug]}))
        self.assertEqual([i["id"] for i in issues], ["ENGPLAT-9", "ENGQA-7", "ENGPLAT-8"])

    def test_a_failed_search_is_text_and_the_other_keys_still_count(self):
        query = fake_query({FLEET_LEAF: RuntimeError("Linear: rate limited, token=abc"), "test_fleet_observability.go": [PIOTR_TICKET]})
        issues, errors = linear_issues("tok", keys_for(SPEC)[:2], query)
        self.assertEqual([i["id"] for i in issues], ["ENGPLAT-1487"])
        self.assertEqual(len(errors), 1)
        self.assertIn("Linear search for name", errors[0])

    def test_the_last_three_comments_are_the_newest_whatever_order_linear_lists_them_in(self):
        shuffled = node("ENGQA-1", "x", "d")
        shuffled["comments"] = {"nodes": [{"body": f"c{i}", "createdAt": f"2026-11-{10 + i:02d}T00:00:00Z", "user": None} for i in (3, 1, 5, 2, 4)]}
        issues, _ = linear_issues("tok", [("name", FLEET_LEAF)], fake_query({FLEET_LEAF: [shuffled]}))
        self.assertEqual([c["text"] for c in issues[0]["comments"]], ["c3", "c4", "c5"])
        self.assertIn("comments(first: 50)", known_issues.ISSUES_QUERY, "a thread longer than the slice must still yield its newest comments")

    def test_descriptions_and_comments_are_cut(self):
        long = node("ENGQA-1", "x", "d" * (MAX_TEXT + 50), comments=("c" * (MAX_COMMENT + 50),))
        issues, _ = linear_issues("tok", [("name", FLEET_LEAF)], fake_query({FLEET_LEAF: [long]}))
        self.assertEqual(len(issues[0]["description"]), MAX_TEXT)
        self.assertEqual(len(issues[0]["comments"][0]["text"]), MAX_COMMENT)


class PullRequestsTest(unittest.TestCase):
    def test_bot_prs_are_found_by_name_or_file_and_carry_the_review_that_declined_them(self):
        search = {SEARCH_LEAF: [pr_item(9652, BODY_9652, draft=True)],
                  "test_fleet_observability.go": [pr_item(9652, BODY_9652, draft=True), pr_item(9653, BODY_9653, state="closed"),
                                                  pr_item(9610, BODY_HUMAN, state="closed", author="anvesh-loft", created="2026-11-10T00:00:00Z")]}
        reviews = {9653: [{"user": {"login": "adriankabala"}, "state": "CHANGES_REQUESTED", "body": "I would rather wait for reconcile."},
                          {"user": {"login": "loft-bot"}, "state": "COMMENTED", "body": "panel"}, {"user": {"login": "cursor[bot]"}, "state": "APPROVED", "body": ""}]}
        comments = {9653: [{"user": {"login": "github-actions[bot]", "type": "Bot"}, "body": "verified", "created_at": "1"},
                           {"user": {"login": "anvesh-loft", "type": "User"}, "body": "Closing this one.", "created_at": "2"}]}
        api = fake_api(search, reviews, comments)
        prs, errors = bot_prs(REPO, SPEC, keys_for(SPEC), api)
        self.assertEqual(errors, [])
        self.assertEqual([p["number"] for p in prs], [9652, 9653, 9610], "newest first, the error key is not searched on GitHub")
        self.assertEqual(sum(1 for c in api.calls if c.startswith("search/")), 2)
        self.assertIn("label%3Aflake-autopilot", api.calls[0])
        self.assertNotIn("%27", api.calls[0], "no apostrophe in the search phrase, GitHub returns nothing for it")
        own, argo, human = prs
        self.assertEqual((own["matched"], own["state"], own["draft"], own["bot"], own["declined"]), (["file", "name"], "open", True, True, False))
        self.assertEqual(own["summary"], "The admin queries before RBAC allows it.\n- one step that polls the review")
        self.assertEqual((argo["matched"], argo["state"], argo["declined"]), (["file"], "closed", True))
        self.assertEqual(argo["reviews"], [{"by": "adriankabala", "state": "changes_requested", "said": "I would rather wait for reconcile."}])
        self.assertEqual(argo["last_comment"]["text"], "Closing this one.")
        self.assertEqual((human["bot"], human["declined"], human["summary"]), (False, False, BODY_HUMAN))

    def test_the_prs_the_flags_come_from_survive_the_cap_and_the_flags_see_every_hit(self):
        siblings = [pr_item(9700 + n, f"## Spec\n`Fleet Observability other {n}`\n`e2e/test_integrations/test_fleet_observability.go:{n}`\n", state="closed",
                            merged=f"2026-11-2{n}T00:00:00Z", created=f"2026-11-2{n}T00:00:00Z") for n in range(6)]
        mine = pr_item(9500, BODY_9652, state="closed", merged="2026-11-02T00:00:00Z", created="2026-11-01T00:00:00Z")
        api = fake_api({SEARCH_LEAF: [mine], "test_fleet_observability.go": siblings + [mine]})
        prs, errors = bot_prs(REPO, SPEC, keys_for(SPEC), api)
        self.assertEqual((errors, len(prs)), ([], known_issues.MAX_PRS))
        self.assertEqual(prs[0]["number"], 9500, "the spec's own merged fix comes before six newer PRs that only share the file")
        self.assertEqual(flags_of([], prs).get("merged_fix"), 9500)
        self.assertEqual(len([c for c in api.calls if "/reviews" in c]), known_issues.MAX_PRS, "a review read per kept PR, none for the ones the cap drops")

    def test_a_pr_found_by_the_file_alone_is_the_specs_own_when_its_body_names_the_spec(self):
        api = fake_api({SEARCH_LEAF: [], "test_fleet_observability.go": [pr_item(9652, BODY_9652, draft=True)]})
        prs, errors = bot_prs(REPO, SPEC, keys_for(SPEC), api)
        self.assertEqual((errors, [(p["number"], p["matched"]) for p in prs]), ([], [(9652, ["file", "name"])]),
                         "the name search dropped the apostrophe phrase; the body still names the spec, so the PR is its own")
        self.assertEqual(flags_of([], prs).get("open_pr"), 9652)
        api = fake_api({SEARCH_LEAF: [], "test_fleet_observability.go": [pr_item(9653, BODY_9653, state="closed")]})
        prs, _ = bot_prs(REPO, SPEC, keys_for(SPEC), api)
        self.assertEqual([(p["number"], p["matched"]) for p in prs], [(9653, ["file"])], "a PR for another spec in the file stays context")

    def test_a_pr_that_only_shares_words_with_the_spec_is_not_one_of_its_prs(self):
        other = pr_item(1, f"## Spec\n`{FLEET} with a proxy`\n")
        prs, _ = bot_prs(REPO, SPEC, [("name", FLEET_LEAF)], fake_api({SEARCH_LEAF: [other]}))
        self.assertEqual(prs, [])

    def test_a_pr_whose_feature_runs_saw_the_spec_fail_is_not_one_of_its_prs(self):
        argo = pr_item(9653, "## Spec\n`ArgoCD v2 Integration platform restart does not trigger re-registration or app churn`\n`e2e/test_integrations/test_argocd_v2.go:1086`\n\n"
                       f"## Root cause\nStale conditions.\n\n## Verification\n- Run 1 failed on `{FLEET}`, specs this PR does not touch\n"
                       "- see e2e/test_integrations/test_fleet_observability.go\n")
        prs, _ = bot_prs(REPO, SPEC, keys_for(SPEC), fake_api({SEARCH_LEAF: [argo], "test_fleet_observability.go": [argo]}))
        self.assertEqual(prs, [], "the name and the file appear only outside the PR's own `## Spec` section")

    def test_a_merged_bot_pr_reads_as_merged_and_a_failed_search_is_text(self):
        api = fake_api({SEARCH_LEAF: [pr_item(9500, BODY_9652, state="closed", merged="2026-11-01T00:00:00Z")],
                        "test_fleet_observability.go": RuntimeError("gh api failed: 422")})
        prs, errors = bot_prs(REPO, SPEC, keys_for(SPEC), api)
        self.assertEqual([(p["number"], p["state"], p["declined"]) for p in prs], [(9500, "merged", False)])
        self.assertEqual(len(errors), 1)
        self.assertIn("GitHub search for file", errors[0])

    def test_a_review_read_that_fails_keeps_the_pr(self):
        def api(path, binary=False):
            if path.startswith("search/"):
                return {"items": [pr_item(9652, BODY_9652)]}
            raise RuntimeError("boom")
        prs, _ = bot_prs(REPO, SPEC, [("name", FLEET_LEAF)], api)
        self.assertEqual(prs[0]["number"], 9652)
        self.assertEqual(prs[0]["error"], "boom")


class FlagsTest(unittest.TestCase):
    def test_flags_name_the_open_issue_and_the_bot_prs_by_state(self):
        issues = [{"id": "ENGAPPS-1221", "open": True, "kind": "unclear", "matched": ["file", "name"]}, {"id": "ENGPLAT-1334", "open": False, "kind": "bug", "matched": ["name"]}]
        prs = [{"number": 9652, "state": "open", "bot": True, "declined": False, "matched": ["file", "name"]},
               {"number": 9653, "state": "closed", "bot": True, "declined": True, "matched": ["name"]},
               {"number": 9500, "state": "merged", "bot": True, "declined": False, "matched": ["name"]},
               {"number": 9428, "state": "merged", "bot": True, "declined": False, "matched": ["file"]}]
        self.assertEqual(flags_of(issues, prs), {"product_bug_open": False, "unclear_open": True, "open_issue": "ENGAPPS-1221",
                                                 "open_pr": 9652, "declined_fix": 9653, "merged_fix": 9500})
        self.assertEqual(flags_of([], prs[3:]), {"product_bug_open": False, "unclear_open": False}, "a PR for another spec in the file is context, not a flag")
        self.assertEqual(flags_of([{"id": "ENGPLAT-9", "open": True, "kind": "bug", "matched": ["name"]}], []), {"product_bug_open": True, "unclear_open": False, "open_issue": "ENGPLAT-9"})
        self.assertEqual(flags_of([], []), {"product_bug_open": False, "unclear_open": False})

    def test_an_issue_that_shares_only_the_file_or_only_an_error_clause_is_context_not_a_flag(self):
        sibling = {"id": "ENGPLAT-8", "open": True, "kind": "bug", "matched": ["file"]}
        clause = {"id": "ENGCP-7", "open": True, "kind": "bug", "matched": ["message"]}
        piotr = {"id": "ENGPLAT-1487", "open": True, "kind": "other", "matched": ["file", "message"]}
        self.assertEqual(flags_of([sibling, clause], []), {"product_bug_open": False, "unclear_open": False})
        self.assertEqual(flags_of([sibling, piotr], []), {"product_bug_open": False, "unclear_open": False, "open_issue": "ENGPLAT-1487"},
                         "a ticket that names the file and the error is about this spec even without its name")


class StampTest(unittest.TestCase):
    def test_the_requester_stamp_is_one_hidden_line_replaced_not_repeated_and_only_a_plain_id(self):
        import verify_fix
        body, who = "## Spec\n`x`\n", "1cbefd64-028d-4961-9749-abb42d0d652b"
        once = known_issues.with_requester(body, who)
        self.assertEqual(once, f"## Spec\n`x`\n\n<!-- flake-autopilot-requester {who} -->\n")
        self.assertEqual(known_issues.requester_in(once), who)
        again = known_issues.with_requester(once, "user-2")
        self.assertEqual((again.count("flake-autopilot-requester"), known_issues.requester_in(again)), (1, "user-2"), "replaced, a fixer that wrote such a line itself does not keep it")
        for bad in ("", "a b", "x --> <!-- y", "a`b", "x" * 65):
            self.assertEqual(known_issues.with_requester(body, bad), body, bad)
        self.assertEqual((known_issues.requester_in(body), known_issues.requester_in(None)), ("", ""))
        self.assertEqual(known_issues.requester_in(verify_fix.with_status(once, "⏳ **Status:** draft, being verified.")), who, "the status block on top leaves it alone")
        both = known_issues.stamped(once, [{"full_name": "x"}])
        self.assertEqual((known_issues.requester_in(both), [s["full_name"] for s in known_issues.stamped_specs(both)]), (who, ["x"]), "next to the search terms")

    def test_the_stamp_carries_the_nightlys_terms_and_is_replaced_not_repeated(self):
        known = {"specs": {FLEET: {"keys": [{"kind": "name", "term": FLEET_LEAF}, {"kind": "message", "term": "query refused: forbidden: forbidden"}]}}}
        other = {"full_name": "Deletion blocks the delete", "file": "e2e/test_deletion.go", "failure_message": "timed out waiting for the cluster to be gone: still has finalizers"}
        specs = known_issues.stamp_specs(known, [SPEC, other, {"leaf": "nameless"}])
        self.assertEqual([s["full_name"] for s in specs], [FLEET, "Deletion blocks the delete"])
        self.assertEqual(specs[0]["keys"], known["specs"][FLEET]["keys"], "the nightly's own terms")
        self.assertEqual([k["kind"] for k in specs[1]["keys"]], ["name", "file", "message", "message"], "a spec the lookup never reached gets terms built the same way")
        self.assertEqual((specs[0]["error"], specs[1]["error"]), ("query refused: forbidden: forbidden", other["failure_message"]),
                         "and the nightly's failure as the verification reads it: Gomega's wrapping gone")
        self.assertEqual(specs[0]["error_sha"], hashlib.sha256(b"query refused: forbidden: forbidden").hexdigest(), "with the digest of the whole reading, for the comparison")
        self.assertNotIn("error_cut", specs[0])
        body = known_issues.stamped(BODY_9652, specs)
        self.assertTrue(body.startswith(BODY_9652.rstrip("\n")))
        self.assertIn(known_issues.STAMP_START + '{"v": 2, "specs": [', body, "the block says its version")
        self.assertEqual(known_issues.stamped_specs(body), specs)
        again = known_issues.stamped(body, specs[:1])
        self.assertEqual((again.count(known_issues.STAMP_START), known_issues.stamped_specs(again)), (1, specs[:1]), "a second stamp replaces the first")
        self.assertEqual(known_issues.stamped_specs("<!-- flake-autopilot-specs {not json} -->"), [])
        self.assertEqual(known_issues.spec_keys({"full_name": FLEET, "keys": specs[0]["keys"]}), [("name", FLEET_LEAF), ("message", "query refused: forbidden: forbidden")])
        self.assertEqual(known_issues.spec_keys(SPEC), keys_for(SPEC))
        long = "the syncer did not report its state " * 100
        cut = known_issues.stamp_specs({}, [spec_for_agent({"full_name": "Long", "failure_message": long})])[0]
        self.assertEqual((cut["error"], cut["error_cut"]), (verify_fix.failure_core(long[:MESSAGE_LIMIT]), True), "a message the group selection cut is stamped without its marker, and the stamp says so")
        self.assertNotIn("[truncated]", cut["error"])
        self.assertNotIn("error_sha", cut, "a cut copy has no whole reading to digest: the verification knows nothing from it")
        crlf = known_issues.stamp_specs({}, [spec_for_agent({"full_name": "Lines", "failure_message": "line of the failure\r\n" * 120})])[0]
        self.assertEqual((crlf["error"].rsplit(None, 1)[0], crlf["error_cut"], "[truncated]" in crlf["error"]), ("line of the failure", True, False),
                         "a cut message of one repeated line reads as that line and the cut word, without the marker, and says it was cut")
        cut = known_issues.stamp_specs({}, [{"full_name": "Long", "failure_message": "x" * (known_issues.MAX_STAMPED_ERROR + 1)}])[0]
        self.assertEqual((len(cut["error"]), cut["error_cut"], cut["error_sha"]), (known_issues.MAX_STAMPED_ERROR, True, hashlib.sha256(b"x" * (known_issues.MAX_STAMPED_ERROR + 1)).hexdigest()),
                         "a failure that reads longer than the cap is cut here, and its digest is of the whole reading")
        quiet = known_issues.stamp_specs({}, [{"full_name": "Quiet"}])[0]
        self.assertEqual((quiet["error"], "error_sha" in quiet), ("", False), "a spec without an error stamps an empty one, without a digest: unknown, not the agent's summary")
        wrapped = known_issues.stamp_specs({}, [{"full_name": "Wrapped", "failure_message": "Timed out after 30.000s.\nExpected\n    <bool>: false\nto be true"}])[0]
        self.assertEqual((wrapped["error"], "error_sha" in wrapped), ("", False), "a failure of only Gomega's wrapping reads as nothing and is stamped so")
        arrow = known_issues.stamped("", known_issues.stamp_specs({}, [{"full_name": "Arrow", "failure_message": "Pending --> Failed --!> Gone\r\n"}]))
        self.assertEqual((arrow.count("-->"), arrow.count("--!>"), known_issues.stamped_specs(arrow)[0]["error"]), (1, 0, "pending --> failed --!> gone"),
                         "an arrow in the error cannot end the hidden block early, and reads back unchanged")
        self.assertEqual([k["term"] for k in known_issues.stamped_specs(arrow)[0]["keys"] if k["kind"] == "message"], ["Pending --> Failed --!> Gone"], "the terms too")
        legacy = '<!-- flake-autopilot-specs {"specs": [{"full_name": "x", "keys": [{"kind": "message", "term": "t"}]}]} -->'
        self.assertEqual(known_issues.stamped_specs(legacy), [{"full_name": "x", "keys": [{"kind": "message", "term": "t"}]}], "a block from before the version reads as before")
        unversioned = '<!-- flake-autopilot-specs {"specs": [{"full_name": "x", "keys": [], "error": "not the whole failure", "error_cut": true, "error_sha": "abc"}]} -->'
        self.assertEqual(known_issues.stamped_specs(unversioned), [{"full_name": "x", "keys": []}], "an error in a block from before the version is not the nightly's whole failure")
        self.assertEqual(known_issues.stamped_specs('<!-- flake-autopilot-specs {"v": "two", "specs": []} -->'), [])


class StampVersionTest(unittest.TestCase):
    def test_the_reading_behind_the_version_is_pinned(self):
        """Open bot PRs keep their version 2 stamps: a change to `failure_core` that changes a digest needs a bump of both
        versions, or identical failures read as lost runs. The pinned digests say when that happens."""
        self.assertEqual(known_issues.ERROR_SINCE, known_issues.STAMP_VERSION)
        refused = 'Unexpected error:\n    <*url.Error | 0xc0001>: {...}\n    Get "https://loft.loft.svc/healthz": dial tcp 10.0.12.7:443: connect: connection refused\noccurred'
        for message, digest in ((FLEET_MESSAGE, "4e941b29fc9ebda44a4b13422ec7d0dadc4a8f02a8441a882c21b13d55b26c8e"), (refused, "a9693a9a1d7889c2d5a6307f40a942dc1b8731d3488d78ff5c365eebb6b9e98d"),
                                ("timed out waiting for the cluster to be gone: still has finalizers", "0e505f2b2002f66cba2e295410f4295be0b39e58c63148cb63113f363a4bb4bf")):
            self.assertEqual(known_issues.stamped_error(message)["error_sha"], digest, message[:40])


class LookupTest(unittest.TestCase):
    def test_without_a_token_linear_is_skipped_and_said_so_and_github_still_runs(self):
        api = fake_api({SEARCH_LEAF: [pr_item(9652, BODY_9652)], "test_fleet_observability.go": []})
        k = lookup(REPO, SPEC, "", query=fake_query({}), api=api)
        self.assertEqual(k["issues"], [])
        self.assertEqual([p["number"] for p in k["prs"]], [9652])
        self.assertEqual(k["errors"], ["no LINEAR_TOKEN, Linear was not searched"])
        self.assertEqual([x["kind"] for x in k["keys"]], ["name", "file", "message"])
        self.assertEqual(k["flags"]["open_pr"], 9652)
        self.assertTrue(k["flags"]["linear_failed"], "the issue flags say nothing when Linear was not searched")
        failing = lookup(REPO, SPEC, "tok", query=fake_query({k: RuntimeError("401") for k in (FLEET_LEAF, "test_fleet_observability.go", "query refused: forbidden: forbidden")}), api=api)
        self.assertTrue(failing["flags"]["linear_failed"])
        self.assertEqual(len(failing["errors"]), 3)
        partial = lookup(REPO, SPEC, "tok", query=fake_query({FLEET_LEAF: RuntimeError("500"), "test_fleet_observability.go": [], "query refused: forbidden: forbidden": []}), api=api)
        self.assertNotIn("linear_failed", partial["flags"], "one failed key out of three is noted, not a failed lookup")

    def test_build_looks_each_spec_up_once_across_groups(self):
        groups = [{"label": "a", "specs": [SPEC]}, {"label": "b", "specs": [SPEC, {"full_name": "Other spec that is long", "leaf": "that is long enough"}]}]
        query = fake_query({FLEET_LEAF: [BOT_TICKET], "that is long enough": []})
        known = build(REPO, groups, "tok", query, fake_api({}))
        self.assertEqual(set(known["specs"]), {"Other spec that is long", FLEET})
        self.assertEqual(query.calls.count(FLEET_LEAF), 1)
        self.assertEqual(known["specs"][FLEET]["flags"]["open_issue"], "ENGAPPS-1221")

    def test_a_lookup_past_the_budget_is_skipped_with_a_note_and_the_fixer_still_runs(self):
        groups = [{"label": "a", "specs": [SPEC, {"full_name": "Other spec that is long", "leaf": "that is long enough"}]}]
        clock = [0]

        def now():
            clock[0] += 100
            return clock[0]
        query = fake_query({FLEET_LEAF: [BOT_TICKET], "that is long enough": []})
        saves = []
        known = build(REPO, groups, "tok", query, fake_api({}), now=now, budget=150, save=lambda k: saves.append(len(k["specs"])))
        self.assertEqual(saves, [1, 2], "what was found is written after every spec, so a killed step leaves it behind")
        self.assertEqual(known["specs"][FLEET]["flags"]["open_issue"], "ENGAPPS-1221")
        other = known["specs"]["Other spec that is long"]
        self.assertEqual((other["issues"], other["prs"], other["errors"]), ([], [], [known_issues.OUT_OF_TIME]))
        self.assertTrue(other["flags"]["linear_failed"], "a skipped spec's issue flags say nothing either way")
        self.assertNotIn("that is long enough", query.calls)
        with open(os.path.join(os.path.dirname(__file__), "..", "..", "..", "workflows", "flake-autopilot.yaml")) as f:
            workflow = f.read()
        step = workflow.split("Look up the tickets", 1)[1][:800]
        self.assertIn("continue-on-error: true", step, "a hung lookup must not cost the fixer its run")
        self.assertIn("timeout-minutes: 4", step, "the select job has ten minutes for everything")
        self.assertIn("QA_BOT_CLIENT_SECRET: ${{ secrets.qa-bot-client-secret }}", step, "the token is minted in the script as the QA Bot, like the ticket steps")
        self.assertIn("LINEAR_TOKEN: ${{ secrets.linear-token }}", step)
        self.assertIn('known_issues.py" --repo "$GITHUB_REPOSITORY" --groups "$WORK_DIR/groups.json" --out "$WORK_DIR/known.json" --summary "$GITHUB_STEP_SUMMARY"', step)
        self.assertIn("${{ runner.temp }}/flake-autopilot/known.json\n", workflow, "known.json travels in the input artifact")
        self.assertIn('--known "$WORK_DIR/known.json" --out "$WORK_DIR/agent-input.json"', workflow, "the fix job hands it to the agent")
        self.assertIn('--github-output "$GITHUB_OUTPUT" --known "$WORK_DIR/known.json" --input "$WORK_DIR/agent-input.json"', workflow,
                      "and stamps the PR it opened with the specs' search terms")
        lookup = 'known_issues.py" --repo "$GITHUB_REPOSITORY" --groups "$WORK_DIR/groups.json" --out "$WORK_DIR/known.json" --summary "$GITHUB_STEP_SUMMARY"'
        asked = 'known_issues.py" --repo "$GITHUB_REPOSITORY" --groups "$WORK_DIR/groups.json" --ticket "$WORK_DIR/ticket.json" --out "$WORK_DIR/known.json" --summary "$GITHUB_STEP_SUMMARY"'
        self.assertEqual((workflow.count(lookup), workflow.count(asked)), (1, 1), "the lookup runs for the nightly's selection and for the ticket's group")
        ticket = workflow[workflow.index("Look up the tickets in every team and state and the earlier bot PRs for the ticket's specs"):]
        self.assertLess(ticket.index("if: steps.ticket-group.outputs.verdict == 'active' && steps.ticket-group.outputs.group-count > 0"), ticket.index(asked),
                        "ticket mode looks the specs up once the ticket's group exists, and leaves out the ticket that started the run")
        nightly = workflow.split("that name the selected specs", 1)[1].split("\n      - name:", 1)[0]
        self.assertIn(lookup, nightly)
        self.assertNotIn("--ticket", nightly, "a nightly run has no ticket to leave out")
        self.assertIn("${{ runner.temp }}/flake-autopilot/groups.json\n            ${{ runner.temp }}/flake-autopilot/known.json\n          retention-days: 14", ticket,
                      "known.json travels with the ticket, so the fix job's `--known` finds it in ticket mode too")

    def test_the_summary_says_when_linear_was_not_searched(self):
        known = {"repo": REPO, "specs": {FLEET: {"issues": [], "prs": [], "flags": {"product_bug_open": False, "unclear_open": False, "linear_failed": True}, "errors": ["no LINEAR_TOKEN, Linear was not searched"]}}}
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "summary.md")
            write_summary(path, known)
            text = open(path).read()
        self.assertIn("| none | none | Linear was not searched |", text)

    def test_summary_names_the_issues_the_prs_the_flags_and_the_failed_lookups(self):
        known = {"repo": REPO, "specs": {FLEET: {
            "issues": [{"id": "ENGAPPS-1221", "url": "https://linear.app/loft/issue/ENGAPPS-1221/x", "team": "ENGAPPS", "state": "Triage", "kind": "unclear", "matched": ["name"]}],
            "prs": [{"number": 9653, "url": "https://github.com/x/pull/9653", "state": "closed", "draft": False,
                     "reviews": [{"by": "adriankabala", "state": "changes_requested", "said": "no"}]}],
            "flags": {"product_bug_open": False, "unclear_open": True, "open_issue": "ENGAPPS-1221", "declined_fix": 9653},
            "errors": ["GitHub search for file 'x': 422"]}}}
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "summary.md")
            write_summary(path, known)
            text = open(path).read()
        self.assertIn("| Fleet Observability Grafana Integration bounds a tenant's metrics queries to what the tenant can see | "
                      "[ENGAPPS-1221 (ENGAPPS, Triage, unclear, by name)](https://linear.app/loft/issue/ENGAPPS-1221/x) | "
                      "[#9653 closed, changes requested by adriankabala](https://github.com/x/pull/9653) | "
                      "open issue ENGAPPS-1221, an unclear ticket is open, an earlier fix PR #9653 was declined |", text)
        self.assertIn("- GitHub search for file 'x': 422", text)

    def test_a_revision_looks_up_the_prs_own_specs_from_verify_json(self):
        with tempfile.TemporaryDirectory() as d:
            verify = os.path.join(d, "verify.json")
            with open(verify, "w") as f:  # the lint refused the diff: no run, and the specs come from the PR body
                json.dump({"repo": REPO, "pr": 42, "filter": "feature: containsAny deletion", "verdict": "failed", "lint": ["::error::flake-lint: e2e/test_deletion.go: a fixed delay added"],
                           "runs": [], "targets": ["Deletion blocks"],
                           "specs": [{"full_name": "Deletion blocks", "file": "e2e/test_deletion.go", "line": 1, "failure_message": "timed out waiting for the cluster to be gone: still has finalizers"}]}, f)
            out = os.path.join(d, "known.json")
            sys.argv = ["known_issues.py", "--repo", REPO, "--verify", verify, "--out", out]
            os.environ.pop("LINEAR_TOKEN", None)
            os.environ.pop("QA_BOT_CLIENT_SECRET", None)
            own = pr_item(42, "## Spec\n`Deletion blocks`\n`e2e/test_deletion.go:1`\n", draft=True)
            earlier = pr_item(40, "## Spec\n`Deletion blocks`\n`e2e/test_deletion.go:1`\n", state="closed", created="2026-11-01T00:00:00Z")
            with mock.patch.object(known_issues, "gh_api", lambda path, binary=False: {"items": [own, earlier]} if path.startswith("search/") else []):
                known_issues.main()
            known = json.load(open(out))
        self.assertEqual(list(known["specs"]), ["Deletion blocks"])
        self.assertEqual([k["kind"] for k in known["specs"]["Deletion blocks"]["keys"]][:3], ["name", "file", "message"],
                         "a revision searches by the name, the file and the error the PR body carries, with or without a run")
        self.assertEqual(known["specs"]["Deletion blocks"]["keys"][1], {"kind": "file", "term": "test_deletion.go"})
        self.assertEqual([p["number"] for p in known["specs"]["Deletion blocks"]["prs"]], [40], "the PR under revision is not an earlier fix of its own spec")
        self.assertEqual(known["specs"]["Deletion blocks"]["flags"].get("declined_fix"), 40)
        self.assertNotIn("open_pr", known["specs"]["Deletion blocks"]["flags"])
        with open(os.path.join(os.path.dirname(__file__), "..", "..", "..", "workflows", "flake-autopilot-verify.yaml")) as f:
            workflow = f.read()
        self.assertIn('known_issues.py" --repo "$GITHUB_REPOSITORY" --verify "$WORK_DIR/verify.json" --out "$WORK_DIR/known.json"', workflow, "the revise job runs the lookup")
        self.assertIn('revise_input.py" --verify "$WORK_DIR/verify.json" --known "$WORK_DIR/known.json"', workflow, "and hands it to the revision input")

    def test_a_revision_uses_the_stamped_terms_and_falls_back_to_the_error_the_spec_failed_with(self):
        with tempfile.TemporaryDirectory() as d:
            verify, out = os.path.join(d, "verify.json"), os.path.join(d, "known.json")
            with open(verify, "w") as f:
                json.dump({"repo": REPO, "pr": 42, "filter": "feature: containsAny deletion", "verdict": "failed", "targets": ["Deletion blocks", "Deletion keeps"],
                           "specs": [{"full_name": "Deletion blocks", "file": "e2e/test_deletion.go", "keys": [{"kind": "name", "term": "Deletion blocks"}, {"kind": "message", "term": "still has finalizers"}]},
                                     {"full_name": "Deletion keeps"}],
                           "runs": [{"n": 1, "targets": {"Deletion blocks": "passed", "Deletion keeps": "failed"}, "failed": {"Deletion keeps": "timed out after 30s: the pod is still there"}}]}, f)
            sys.argv = ["known_issues.py", "--repo", REPO, "--verify", verify, "--out", out]
            os.environ.pop("LINEAR_TOKEN", None)
            os.environ.pop("QA_BOT_CLIENT_SECRET", None)
            with mock.patch.object(known_issues, "gh_api", lambda path, binary=False: {"items": []} if path.startswith("search/") else []):
                known_issues.main()
            with open(out) as f:
                known = json.load(f)
        self.assertEqual(known["specs"]["Deletion blocks"]["keys"], [{"kind": "name", "term": "Deletion blocks"}, {"kind": "message", "term": "still has finalizers"}],
                         "the nightly's own terms, as stamped on the PR, whatever the body says")
        self.assertEqual(known["specs"]["Deletion keeps"]["keys"], [{"kind": "name", "term": "Deletion keeps"}, {"kind": "message", "term": "timed out after 30s: the pod is still there"},
                                                                    {"kind": "message", "term": "the pod is still there"}],
                         "a draft from before the stamp: the error the spec failed with at the PR head")

    def test_the_lookup_file_is_replaced_whole_so_a_killed_step_leaves_the_last_checkpoint(self):
        with tempfile.TemporaryDirectory() as d:
            groups, out = os.path.join(d, "groups.json"), os.path.join(d, "known.json")
            with open(groups, "w") as f:
                json.dump({"selected": [{"label": "g", "specs": [{"full_name": "Deletion blocks"}]}]}, f)
            with open(out, "w") as f:
                f.write('{"specs": {"earlier": {}}}')
            sys.argv = ["known_issues.py", "--repo", REPO, "--groups", groups, "--out", out]
            os.environ.pop("LINEAR_TOKEN", None)
            os.environ.pop("QA_BOT_CLIENT_SECRET", None)

            def killed(obj, f, **kw):  # the step's time cap hits mid-write
                f.write('{"specs": {"Deletion blo')
                raise KeyboardInterrupt
            with mock.patch.object(known_issues, "gh_api", lambda path, binary=False: {"items": []} if path.startswith("search/") else []), \
                    mock.patch.object(known_issues.json, "dump", killed):
                with self.assertRaises(KeyboardInterrupt):
                    known_issues.main()
            with open(out) as f:
                self.assertEqual(json.load(f), {"specs": {"earlier": {}}}, "the file is the last whole checkpoint, never a cut one")

    def test_a_linear_sign_in_failure_still_searches_github(self):
        with tempfile.TemporaryDirectory() as d:
            groups = os.path.join(d, "groups.json")
            with open(groups, "w") as f:
                json.dump({"selected": [{"label": "a", "specs": [SPEC]}], "skipped": []}, f)
            out = os.path.join(d, "known.json")
            sys.argv = ["known_issues.py", "--repo", REPO, "--groups", groups, "--out", out]
            own = pr_item(9652, BODY_9652, draft=True)
            with mock.patch.object(known_issues, "linear_token", lambda env: (_ for _ in ()).throw(RuntimeError("token mint failed: HTTP 503"))), \
                    mock.patch.object(known_issues, "gh_api", lambda path, binary=False: {"items": [own]} if path.startswith("search/") else []):
                known_issues.main()
            k = json.load(open(out))["specs"][FLEET]
        self.assertEqual([p["number"] for p in k["prs"]], [9652], "a Linear outage must not hide the bot's PRs")
        self.assertTrue(k["flags"]["linear_failed"])
        self.assertEqual(k["errors"], ["Linear sign-in failed, Linear was not searched: token mint failed: HTTP 503"])

    def test_main_leaves_out_the_ticket_of_a_ticket_run_and_of_a_ticket_runs_pr(self):
        empty = {"repo": REPO, "specs": {}}
        with tempfile.TemporaryDirectory() as d:
            groups, ticket, verify, out = (os.path.join(d, n) for n in ("groups.json", "ticket.json", "verify.json", "known.json"))
            with open(groups, "w") as f:
                json.dump({"selected": [{"label": "a", "specs": [SPEC]}]}, f)
            with open(ticket, "w") as f:
                json.dump({"status": "one", "ticket": {"id": "ENGQA-1174", "url": "https://linear.app/loft/issue/ENGQA-1174/x"}}, f)
            with open(verify, "w") as f:
                json.dump({"repo": REPO, "pr": 42, "filter": "feature: x", "runs": [], "targets": ["Deletion blocks"], "specs": []}, f)
            os.environ.pop("LINEAR_TOKEN", None)
            os.environ.pop("QA_BOT_CLIENT_SECRET", None)

            def asked_with(argv, body=None):
                sys.argv = ["known_issues.py", "--repo", REPO, "--out", out] + argv
                with mock.patch.object(known_issues, "build", return_value=empty) as b, \
                        mock.patch.object(known_issues, "gh_api", lambda path, binary=False: {"body": body} if path == f"repos/{REPO}/pulls/42" else {}):
                    known_issues.main()
                return b.call_args.kwargs["asked"]
            self.assertEqual(asked_with(["--groups", groups, "--ticket", ticket]), "ENGQA-1174")
            self.assertEqual(asked_with(["--groups", groups]), "", "a nightly run leaves nothing out")
            self.assertEqual(asked_with(["--groups", groups, "--ticket", os.path.join(d, "missing.json")]), "")
            first = "Opened by the flake fixer bot for [ENGQA-7](https://linear.app/loft/issue/ENGQA-7) after nightly run [1](u). Draft until a person reviews it."
            self.assertEqual(asked_with(["--verify", verify], first + "\n\n## Spec\n`x`\n"), "ENGQA-7", "a revision of a ticket run's PR leaves that ticket out too")
            self.assertEqual(asked_with(["--verify", verify], "Opened by the flake fixer bot after nightly run [1](u)."), "", "a nightly's PR names no ticket")
            import verify_fix
            marked = verify_fix.with_status(first + "\n\n## Spec\n`x`\n", "🙋 **Status:** draft, needs a person.")
            self.assertEqual(asked_with(["--verify", verify], marked), "ENGQA-7", "a revision runs after the verification put its status block on top of the body")
            self.assertEqual(asked_with(["--verify", verify], None), "", "a PR that cannot be read leaves nothing out")
        from slack_thread import ticket_of
        self.assertEqual(known_issues.ASKED_LINE.match(first).group(1), ticket_of(first)[0], "the lookup and the ticket replies read the PR's first line the same way")
        import slack_thread
        self.assertEqual(known_issues.STATUS_BLOCK.pattern, slack_thread.STATUS_BLOCK.pattern)
        self.assertEqual(ticket_of(marked)[0], "ENGQA-7")

    def test_main_writes_an_empty_lookup_when_nothing_was_selected(self):
        with tempfile.TemporaryDirectory() as d:
            groups = os.path.join(d, "groups.json")
            with open(groups, "w") as f:
                json.dump({"selected": [], "skipped": []}, f)
            out, summary = os.path.join(d, "known.json"), os.path.join(d, "summary.md")
            sys.argv = ["known_issues.py", "--repo", REPO, "--groups", groups, "--out", out, "--summary", summary]
            os.environ.pop("LINEAR_TOKEN", None)
            os.environ.pop("QA_BOT_CLIENT_SECRET", None)
            known_issues.main()
            self.assertEqual(json.load(open(out)), {"repo": REPO, "specs": {}})
            self.assertIn("| no spec selected | | | |", open(summary).read())


if __name__ == "__main__":
    unittest.main()
