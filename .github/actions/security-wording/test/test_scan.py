import dataclasses
import importlib.util
import io
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ACTION = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("scan", ACTION / "src" / "scan.py")
scan = importlib.util.module_from_spec(spec)
sys.modules["scan"] = scan
spec.loader.exec_module(scan)

RULES = scan.load_rules()
DATA = tomllib.loads((ACTION / "rules.toml").read_text(encoding="utf-8"))


def held(text, dependency=False, rules=RULES):
    return [m.term for m in scan.find(rules, scan.Source("test", text, dependency))]


def run(env, tmp_path, rules_path=scan.RULES_PATH):
    output = tmp_path / "output"
    summary = tmp_path / "summary"
    output.unlink(missing_ok=True)
    summary.unlink(missing_ok=True)
    env = {"GITHUB_OUTPUT": str(output), "GITHUB_STEP_SUMMARY": str(summary), **env}
    out = io.StringIO()
    code = scan.main(env, out, rules_path)
    outputs = dict(line.split("=", 1) for line in output.read_text().splitlines())
    return code, outputs, out.getvalue(), summary.read_text() if summary.exists() else ""


# --- the rules file -------------------------------------------------------


@pytest.mark.parametrize("entry", DATA["term"], ids=lambda e: e["id"])
def test_every_term_example_is_held(entry):
    assert entry.get("examples"), f"term {entry['id']} needs an example"
    for example in entry["examples"]:
        assert entry["id"] in held(example), example


@pytest.mark.parametrize("entry", DATA["allow"], ids=lambda e: e["id"])
def test_every_allow_example_is_a_cleared_false_positive(entry):
    assert entry.get("reason"), f"allow {entry['id']} needs a reason"
    assert entry.get("examples"), f"allow {entry['id']} needs an example"
    without_allows = dataclasses.replace(RULES, allows=())
    for example in entry["examples"]:
        # Each example must contain a term match, or it proves nothing.
        assert held(example, rules=without_allows), f"{example!r} matches no term"
        assert held(example) == [], example


def test_ids_are_unique():
    ids = [e["id"] for e in DATA["term"] + DATA["allow"]]
    assert len(ids) == len(set(ids))


def test_an_allow_entry_clears_only_the_text_it_covers():
    assert held("set the securityContext and ship a security fix") == ["security"]


def test_one_finding_per_term_and_line():
    assert held("leak here and leak there") == ["leak"]
    assert held("leak here\nleak there") == ["leak", "leak"]


def test_neutral_wording_passes():
    assert held("fix(syncer): check the owner before deleting the host object") == []


def test_short_terms_need_word_boundaries():
    assert held("force the resource to reconcile, source of truth") == []
    assert held("an RCE in the loader") == ["rce"]


def test_cve_term_needs_an_id():
    assert held("ci: route cve scan alerts to the channel") == []
    assert held("uses cve-scan/v1") == []


def test_invalid_rules_are_an_error(tmp_path):
    bad = tmp_path / "rules.toml"
    bad.write_text("dependency-subject = '^x'\n[[term]]\nid = 'broken'\npattern = '('\n")
    with pytest.raises(scan.ScanError, match="broken"):
        scan.load_rules(bad)
    bad.write_text("dependency-subject = '^x'\n")
    with pytest.raises(scan.ScanError, match="no terms"):
        scan.load_rules(bad)


def test_invalid_rules_file_reports_error_output(tmp_path):
    bad = tmp_path / "rules.toml"
    bad.write_text("not toml [")
    code, outputs, log, _ = run({"INPUT_TITLE": "x"}, tmp_path, bad)
    assert (code, outputs["result"]) == (1, "error")


# --- dependency changes ------------------------------------------------------


@pytest.mark.parametrize(
    "title",
    [
        "fix(deps): update module example.com/lib to v1.2.3 [security]",
        "chore(deps): bump lib to v2 for CVE-2099-12345",
        "build(deps-dev): bump tool, fixes GHSA-aaaa-bbbb-cccc",
        "[release-5.0] chore(deps): security updates for the release line (#100)",
        "fix(deps): bump images to drop vulnerable binaries",
    ],
)
def test_dependency_subject_clears_advisory_references(title):
    assert scan.is_dependency(RULES, title)
    assert held(title, dependency=True) == []


def test_dependency_subject_does_not_clear_other_terms():
    assert held("fix(deps): close an authorization bypass", dependency=True) == ["bypass"]


def test_advisory_reference_outside_a_dependency_change_is_held():
    assert not scan.is_dependency(RULES, "fix(api): validate the owner (CVE-2099-12345)")
    assert held("fix(api): validate the owner (CVE-2099-12345)") == ["cve-id"]


def test_a_scope_that_merely_contains_deps_is_not_a_dependency_subject():
    assert not scan.is_dependency(RULES, "fix(depsolver): security fix")


# --- sources -----------------------------------------------------------------


def test_title_and_body_are_scanned(tmp_path):
    code, outputs, log, summary = run({"INPUT_TITLE": "fix(api): neutral", "INPUT_BODY": "This closes a bypass."}, tmp_path)
    assert (code, outputs["result"], outputs["match-count"]) == (0, "match", "1")
    assert "pull request body, line 1: 'bypass'" in log
    assert "| pull request body | 1 | bypass |" in summary


def test_body_comments_and_bot_summaries_are_not_scanned(tmp_path):
    body = (
        "Neutral description.\n<!-- template: mention any security impact -->\n"
        "<!-- CURSOR_SUMMARY -->\nRisk: touches privilege checks.\n<!-- /CURSOR_SUMMARY -->\n"
    )
    _, outputs, _, _ = run({"INPUT_BODY": body}, tmp_path)
    assert outputs["result"] == "pass"


def test_dependency_pull_request_body_is_skipped(tmp_path):
    env = {"INPUT_TITLE": "chore(deps): update lib to v2", "INPUT_BODY": "Upstream notes: fixed an XSS in the editor."}
    _, outputs, _, _ = run(env, tmp_path)
    assert outputs["result"] == "pass"


def test_clean_text_passes(tmp_path):
    code, outputs, log, summary = run({"INPUT_TITLE": "feat(ui): add a filter to the cluster list"}, tmp_path)
    assert (code, outputs) == (0, {"result": "pass", "match-count": "0", "skipped": "false"})
    assert "No security wording found." in summary


def test_text_file_judges_each_entry_on_its_own(tmp_path):
    notes = tmp_path / "notes.md"
    notes.write_text(
        "## Changes\n"
        "* 1a2b3c4 fix(deps): update module example.com/lib to v1.2.3 [security]\n"
        "- chore(deps): bump lib for CVE-2099-12345 (#12)\n"
        "* 5d6e7f8 fix(auth): security fix for tokens\n"
    )
    code, outputs, log, _ = run({"INPUT_TEXT_FILE": str(notes)}, tmp_path)
    assert (code, outputs["result"], outputs["match-count"]) == (0, "match", "1")
    assert "file notes.md, line 4: 'security'" in log


def test_unreadable_text_file_is_an_error(tmp_path):
    code, outputs, log, _ = run({"INPUT_TEXT_FILE": str(tmp_path / "missing.md")}, tmp_path)
    assert (code, outputs["result"]) == (1, "error")


def test_nothing_to_scan_is_an_error(tmp_path):
    # A mis-wired caller whose expressions all resolved empty must not go green.
    code, outputs, log, _ = run({"INPUT_TITLE": "", "INPUT_FROM": ""}, tmp_path)
    assert (code, outputs["result"]) == (1, "error")
    assert "nothing to scan" in log


def test_invalid_inputs_are_errors(tmp_path):
    assert run({"INPUT_TITLE": "x", "INPUT_COMMIT_SCOPE": "body"}, tmp_path)[1]["result"] == "error"
    assert run({"INPUT_TITLE": "x", "INPUT_FAIL_ON_MATCH": "yes"}, tmp_path)[1]["result"] == "error"


def test_fail_on_match(tmp_path):
    code, outputs, _, _ = run({"INPUT_TITLE": "fix: an exploit", "INPUT_FAIL_ON_MATCH": "true"}, tmp_path)
    assert (code, outputs["result"]) == (1, "match")
    code, outputs, _, _ = run({"INPUT_TITLE": "fix: neutral", "INPUT_FAIL_ON_MATCH": "true"}, tmp_path)
    assert (code, outputs["result"]) == (0, "pass")


def test_logged_text_cannot_start_a_workflow_command(tmp_path):
    _, _, log, summary = run({"INPUT_TITLE": "fix: neutral\r::error::forged leak\x60<b>|"}, tmp_path)
    assert not any(line.lstrip().startswith("::error") for line in log.splitlines())
    assert "| ::error::forged leak" in log
    assert "<b>" not in summary


# --- commit ranges -------------------------------------------------------------


def git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path, monkeypatch):
    path = tmp_path / "repo"
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    git(path, "config", "user.email", "test@example.com")
    git(path, "config", "user.name", "test")
    git(path, "commit", "-q", "--allow-empty", "-m", "chore: base")
    monkeypatch.chdir(path)
    return path


def test_commit_bodies_are_scanned_in_full_scope(repo, tmp_path):
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "-q", "--allow-empty", "-m", "fix(api): check the owner\n\nThis closed a bypass.")
    git(repo, "commit", "-q", "--allow-empty", "-m", "chore(deps): bump lib [security]\n\nPicks up CVE-2099-12345.")
    code, outputs, log, _ = run({"INPUT_FROM": base, "INPUT_TO": "HEAD"}, tmp_path)
    assert (outputs["result"], outputs["match-count"]) == ("match", "1")
    assert "line 3: 'bypass'" in log


def test_subject_scope_reads_only_the_first_line(repo, tmp_path):
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "commit", "-q", "--allow-empty", "-m", "fix(api): check the owner\n\nThis closed a bypass.")
    _, outputs, _, _ = run({"INPUT_FROM": base, "INPUT_TO": "HEAD", "INPUT_COMMIT_SCOPE": "subject"}, tmp_path)
    assert outputs["result"] == "pass"


def test_merge_commits_are_not_scanned(repo, tmp_path):
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-q", "-b", "topic")
    git(repo, "commit", "-q", "--allow-empty", "-m", "fix: neutral")
    git(repo, "checkout", "-q", "main")
    git(repo, "commit", "-q", "--allow-empty", "-m", "chore: other")
    git(repo, "merge", "-q", "--no-ff", "topic", "-m", "Merge a security branch")
    _, outputs, _, _ = run({"INPUT_FROM": base, "INPUT_TO": "HEAD"}, tmp_path)
    assert outputs["result"] == "pass"


@pytest.mark.parametrize("bad", ["--output=/tmp/x", "a b"])
def test_option_like_revisions_are_refused(repo, tmp_path, bad):
    code, outputs, log, _ = run({"INPUT_FROM": bad, "INPUT_TO": "HEAD"}, tmp_path)
    assert (code, outputs["result"]) == (1, "error")


def test_missing_revision_is_an_error(repo, tmp_path):
    code, outputs, log, _ = run({"INPUT_FROM": "0" * 40, "INPUT_TO": "HEAD"}, tmp_path)
    assert (code, outputs["result"]) == (1, "error")
    assert "fetch-depth: 0" in log


# --- skip-branches -------------------------------------------------------------


def test_same_repository_branch_is_skipped(tmp_path):
    env = {
        "INPUT_TITLE": "an exploit",
        "INPUT_BRANCH": "automation/sync-from-oss-main",
        "INPUT_SKIP_BRANCHES": "automation/sync-from-oss-*",
        "INPUT_HEAD_REPOSITORY": "loft-sh/example",
        "GITHUB_REPOSITORY": "loft-sh/example",
    }
    code, outputs, _, _ = run(env, tmp_path)
    assert (code, outputs) == (0, {"result": "skipped", "match-count": "0", "skipped": "true"})


def test_fork_cannot_skip_by_branch_name(tmp_path):
    env = {
        "INPUT_TITLE": "an exploit",
        "INPUT_BRANCH": "automation/sync-from-oss-main",
        "INPUT_SKIP_BRANCHES": "automation/sync-from-oss-*",
        "INPUT_HEAD_REPOSITORY": "someone/example",
        "GITHUB_REPOSITORY": "loft-sh/example",
    }
    _, outputs, log, _ = run(env, tmp_path)
    assert (outputs["result"], outputs["skipped"]) == ("match", "false")
    assert "fork" in log
