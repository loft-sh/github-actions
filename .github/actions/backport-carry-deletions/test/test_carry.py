"""carry.py against real throwaway git repos with a local bare remote. The backport
bot is simulated the way sorenlouv/backport commits with commitConflicts:
`git cherry-pick -x`, then `git add --all` and `git commit --no-edit`.
No network, no tokens."""
from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "carry.py"


def load():
    spec = importlib.util.spec_from_file_location("backport_carry_deletions", SRC)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


carry = load()

TARGET = "release-1.0"
BRANCH = f"backport/{TARGET}/pr-7"


def git(repo: Path, *args: str, check: bool = True) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=check,
                          capture_output=True, text=True).stdout.strip()


def write(repo: Path, path: str, text: str) -> None:
    (repo / path).parent.mkdir(parents=True, exist_ok=True)
    (repo / path).write_text(text)


def commit_all(repo: Path, subject: str) -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", subject)
    return git(repo, "rev-parse", "HEAD")


def tree(repo: Path, rev: str) -> set[str]:
    return set(git(repo, "ls-tree", "-r", "--name-only", rev).splitlines())


class FakeGitHub:
    def __init__(self, comments=None, prs=None, fail_labels=False, on_label=None):
        self.calls: list[tuple[str, str, dict | None]] = []
        self.comments = comments or []
        self.prs = [{"number": 42}] if prs is None else prs
        self.fail_labels = fail_labels
        self.on_label = on_label

    def __call__(self, method, path, body=None):
        self.calls.append((method, path, body))
        if path.startswith("/repos/acme/app/pulls?"):
            return self.prs
        if path == "/repos/acme/app/issues/42/labels":
            if self.on_label:
                self.on_label()
            if self.fail_labels:
                raise RuntimeError("HTTP 403: Resource not accessible by integration")
            return [{"name": body["labels"][0]}]
        if path == "/user":
            # What an Actions or GitHub App token gets (sandbox run 50367611708).
            raise RuntimeError("HTTP Error 403: Forbidden")
        if path.startswith("/repos/acme/app/issues/42/comments?"):
            return self.comments
        return {}


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A clone whose main and release-1.0 share a base, pushed to a bare remote.
    The working directory is the clone, as in the Actions job."""
    for key, value in {"GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "test@example.com",
                       "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "test@example.com",
                       "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig"),
                       "GIT_CONFIG_NOSYSTEM": "1",
                       "GITHUB_OUTPUT": str(tmp_path / "output")}.items():
        monkeypatch.setenv(key, value)
    for key in ("GH_TOKEN", "TARGET_BRANCHES", "PR_NUMBER", "TARGET_BRANCH", "BACKPORT_BRANCH",
                "PUSH", "REMOTE"):
        monkeypatch.delenv(key, raising=False)
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
    clone = tmp_path / "clone"
    subprocess.run(["git", "init", "-q", "-b", "main", str(clone)], check=True)
    git(clone, "remote", "add", "origin", str(remote))
    write(clone, ".github/workflows/go-licenses.yaml", "name: licenses\non: push\n")
    write(clone, "docs/report.mdx", "# report\n")
    write(clone, "Justfile", "build:\n\tgo build\n")
    write(clone, "unchanged.txt", "same on both\n")
    commit_all(clone, "base")
    git(clone, "push", "-q", "origin", "main", f"main:{TARGET}")
    git(clone, "fetch", "-q", "origin")
    # No test reaches GitHub: the comment goes to a fake unless a test swaps it.
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/app")
    monkeypatch.setattr(carry, "api", FakeGitHub())
    monkeypatch.chdir(clone)
    return clone


def on_release(repo: Path, change) -> None:
    """Commit change on the release branch and push it."""
    git(repo, "checkout", "-q", "-B", TARGET, f"origin/{TARGET}")
    change(repo)
    commit_all(repo, "release change")
    git(repo, "push", "-q", "origin", TARGET)
    git(repo, "checkout", "-q", "main")


def on_main(repo: Path, change, subject: str = "feat: source change") -> str:
    git(repo, "checkout", "-q", "main")
    change(repo)
    sha = commit_all(repo, subject)
    git(repo, "push", "-q", "origin", "main")
    return sha


def bot_backport(repo: Path, *sources: str, branch: str = BRANCH) -> str:
    """Cherry-pick sources onto the release branch as the backport bot does with
    commitConflicts, and push the branch."""
    git(repo, "fetch", "-q", "origin")
    git(repo, "checkout", "-q", "-B", branch, f"origin/{TARGET}")
    for sha in sources:
        picked = subprocess.run(["git", "-C", str(repo), "cherry-pick", "-x", sha], capture_output=True)
        if picked.returncode != 0:
            git(repo, "add", "--all")
            git(repo, "commit", "-q", "--no-edit")
    git(repo, "push", "-q", "origin", branch)
    git(repo, "checkout", "-q", "main")
    return git(repo, "rev-parse", branch)


def outputs(repo: Path) -> dict[str, str]:
    path = Path(carry.os.environ["GITHUB_OUTPUT"])
    return dict(line.split("=", 1) for line in path.read_text().splitlines()) if path.exists() else {}


def remote_tip(repo: Path, branch: str = BRANCH) -> str:
    git(repo, "fetch", "-q", "origin")
    return f"origin/{branch}"


def delete_licenses(repo: Path) -> None:
    (repo / ".github/workflows/go-licenses.yaml").unlink()
    write(repo, "Justfile", "build:\n\tgo build ./...\n")


def edit_licenses_on_release(repo: Path) -> None:
    write(repo, ".github/workflows/go-licenses.yaml", "name: licenses\non: [push, pull_request]\n")


# --- the reported case: DEVOPS-2324, loft-enterprise #10230 onto release-4.11 ---

def test_carries_a_deletion_the_conflicted_pick_kept(repo):
    on_release(repo, edit_licenses_on_release)
    source = on_main(repo, delete_licenses)
    tip = bot_backport(repo, source)
    # The bug as the bot leaves it: the deletion is lost and no marker says so.
    assert ".github/workflows/go-licenses.yaml" in tree(repo, tip)
    assert "#\t.github/workflows/go-licenses.yaml" in git(repo, "log", "-1", "--format=%B", tip)

    result = carry.carry(TARGET, BRANCH, "origin", push=True)

    after = remote_tip(repo)
    assert ".github/workflows/go-licenses.yaml" not in tree(repo, after)
    assert git(repo, "show", f"{after}:Justfile") == "build:\n\tgo build ./..."
    assert git(repo, "rev-parse", f"{after}^") == tip
    assert git(repo, "log", "-1", "--format=%s%n%an", after) == (
        "fix(backport): delete the files the source change deletes\ngithub-actions[bot]")
    assert result["conclusion"] == "carried"
    assert result["deleted"] == [".github/workflows/go-licenses.yaml"]
    assert result["commit"] == git(repo, "rev-parse", after)


def test_main_reports_carried_and_never_touches_the_checkout(repo, monkeypatch):
    on_release(repo, edit_licenses_on_release)
    tip = bot_backport(repo, on_main(repo, delete_licenses))
    head, status = git(repo, "rev-parse", "HEAD"), git(repo, "status", "--porcelain")
    monkeypatch.setenv("TARGET_BRANCHES", json.dumps([TARGET]))
    monkeypatch.setenv("PR_NUMBER", "7")

    assert carry.main() == 0

    out = outputs(repo)
    assert out["conclusion"] == "carried"
    assert json.loads(out["result"])[0]["deleted"] == [".github/workflows/go-licenses.yaml"]
    assert git(repo, "rev-parse", f"{remote_tip(repo)}^") == tip
    assert git(repo, "rev-parse", "HEAD") == head
    assert git(repo, "status", "--porcelain") == status


def test_second_run_is_a_no_op(repo):
    on_release(repo, edit_licenses_on_release)
    bot_backport(repo, on_main(repo, delete_licenses))
    carry.carry(TARGET, BRANCH, "origin", push=True)
    first = git(repo, "rev-parse", remote_tip(repo))

    result = carry.carry(TARGET, BRANCH, "origin", push=True)

    assert result["conclusion"] == "unchanged"
    assert git(repo, "rev-parse", remote_tip(repo)) == first


def test_dry_run_builds_the_commit_and_leaves_the_branch(repo):
    on_release(repo, edit_licenses_on_release)
    tip = bot_backport(repo, on_main(repo, delete_licenses))

    result = carry.carry(TARGET, BRANCH, "origin", push=False)

    assert result["conclusion"] == "carried"
    assert ".github/workflows/go-licenses.yaml" not in tree(repo, result["commit"])
    assert git(repo, "rev-parse", remote_tip(repo)) == tip


# --- what it must leave alone ---

def test_clean_deletion_is_not_touched(repo):
    tip = bot_backport(repo, on_main(repo, delete_licenses))
    assert ".github/workflows/go-licenses.yaml" not in tree(repo, tip)

    result = carry.carry(TARGET, BRANCH, "origin", push=True)

    assert result["conclusion"] == "unchanged"
    assert git(repo, "rev-parse", remote_tip(repo)) == tip


def test_text_conflict_with_markers_is_left_for_review(repo):
    on_release(repo, lambda r: write(r, "Justfile", "build:\n\tgo build -v\n"))
    tip = bot_backport(repo, on_main(repo, lambda r: write(r, "Justfile", "build:\n\tgo build -race\n")))
    assert "<<<<<<< " in git(repo, "show", f"{tip}:Justfile")

    result = carry.carry(TARGET, BRANCH, "origin", push=True)

    assert result["conclusion"] == "unchanged"
    assert result["review"] == []
    assert git(repo, "rev-parse", remote_tip(repo)) == tip


def test_file_a_later_source_commit_restores_is_kept(repo):
    on_release(repo, edit_licenses_on_release)
    first = on_main(repo, delete_licenses)
    second = on_main(repo, lambda r: write(r, ".github/workflows/go-licenses.yaml", "name: back\n"),
                     subject="feat: restore it")
    tip = bot_backport(repo, first, second, branch=f"{BRANCH}_pr-7")

    result = carry.carry(TARGET, BRANCH, "origin", push=True)

    assert result["branch"] == f"{BRANCH}_pr-7"
    assert result["conclusion"] == "unchanged"
    assert git(repo, "rev-parse", remote_tip(repo, f"{BRANCH}_pr-7")) == tip


def test_file_changed_after_the_pick_is_kept(repo):
    on_release(repo, edit_licenses_on_release)
    bot_backport(repo, on_main(repo, delete_licenses))
    git(repo, "checkout", "-q", "-B", BRANCH, f"origin/{BRANCH}")
    write(repo, ".github/workflows/go-licenses.yaml", "name: kept on purpose\n")
    tip = commit_all(repo, "fix: keep the workflow on this line")
    git(repo, "push", "-q", "origin", BRANCH)
    git(repo, "checkout", "-q", "main")

    result = carry.carry(TARGET, BRANCH, "origin", push=True)

    assert result["conclusion"] == "unchanged"
    assert git(repo, "rev-parse", remote_tip(repo)) == tip


def test_file_the_release_branch_deleted_is_reported_not_changed(repo):
    on_release(repo, lambda r: (r / "docs/report.mdx").unlink())
    tip = bot_backport(repo, on_main(repo, lambda r: write(r, "docs/report.mdx", "# report v2\n")))
    assert "docs/report.mdx" in tree(repo, tip)

    result = carry.carry(TARGET, BRANCH, "origin", push=True)

    assert result["conclusion"] == "unchanged"
    assert result["review"] == ["docs/report.mdx"]
    assert git(repo, "rev-parse", remote_tip(repo)) == tip


def test_both_directions_in_one_pick(repo):
    def release(r):
        edit_licenses_on_release(r)
        (r / "docs/report.mdx").unlink()

    def source(r):
        delete_licenses(r)
        write(r, "docs/report.mdx", "# report v2\n")

    on_release(repo, release)
    bot_backport(repo, on_main(repo, source))

    result = carry.carry(TARGET, BRANCH, "origin", push=True)

    assert result["deleted"] == [".github/workflows/go-licenses.yaml"]
    assert result["review"] == ["docs/report.mdx"]
    assert "docs/report.mdx" in tree(repo, remote_tip(repo))


# --- branches, inputs, failures ---

def test_missing_branch_is_skipped(repo, monkeypatch):
    monkeypatch.setenv("TARGET_BRANCHES", json.dumps([TARGET]))
    monkeypatch.setenv("PR_NUMBER", "7")

    assert carry.main() == 0

    out = outputs(repo)
    assert out["conclusion"] == "skipped"
    assert "no backport/release-1.0/pr-7 branch" in out["reason"]


def test_one_target_carried_and_one_skipped(repo, monkeypatch):
    on_release(repo, edit_licenses_on_release)
    bot_backport(repo, on_main(repo, delete_licenses))
    monkeypatch.setenv("TARGET_BRANCHES", json.dumps(["release-0.9", TARGET]))
    monkeypatch.setenv("PR_NUMBER", "7")

    carry.main()

    out = outputs(repo)
    assert out["conclusion"] == "carried"
    assert [r["conclusion"] for r in json.loads(out["result"])] == ["skipped", "carried"]


def test_single_target_and_branch_inputs(repo, monkeypatch):
    on_release(repo, edit_licenses_on_release)
    bot_backport(repo, on_main(repo, delete_licenses))
    monkeypatch.setenv("TARGET_BRANCH", TARGET)
    monkeypatch.setenv("BACKPORT_BRANCH", BRANCH)

    carry.main()

    assert outputs(repo)["conclusion"] == "carried"


def test_missing_pr_number_is_skipped(repo, monkeypatch):
    monkeypatch.setenv("TARGET_BRANCHES", json.dumps([TARGET]))

    carry.main()

    assert outputs(repo)["conclusion"] == "skipped"


def test_failure_is_advisory(repo, monkeypatch):
    on_release(repo, edit_licenses_on_release)
    bot_backport(repo, on_main(repo, delete_licenses))
    monkeypatch.setenv("TARGET_BRANCHES", json.dumps([TARGET]))
    monkeypatch.setenv("PR_NUMBER", "7")

    def broken(*args, **kwargs):
        raise RuntimeError("push rejected")

    monkeypatch.setattr(carry, "commit_deletions", broken)

    assert carry.main() == 0
    out = outputs(repo)
    assert out["conclusion"] == "failed"
    assert "push rejected" in out["reason"]


def test_parse_reads_the_source_and_conflicts():
    message = ("fix: x (#1)\n\nbody\n\n(cherry picked from commit " + "a" * 40 + ")\n\n"
               "# Conflicts:\n#\tdocs/a b.mdx\n#\t.github/workflows/x.yaml\n")
    assert carry.parse(message) == ("a" * 40, ["docs/a b.mdx", ".github/workflows/x.yaml"])
    assert carry.parse("fix: clean pick\n\n(cherry picked from commit " + "b" * 40 + ")") == ("b" * 40, [])
    assert carry.parse("fix: by hand") == (None, [])


# --- the backport PR comment ---

def test_comment_names_the_carried_files_and_the_commit(repo, monkeypatch):
    on_release(repo, edit_licenses_on_release)
    bot_backport(repo, on_main(repo, delete_licenses))
    fake = FakeGitHub()
    monkeypatch.setattr(carry, "api", fake)

    result = carry.carry(TARGET, BRANCH, "origin", push=True)

    posts = [c for c in fake.calls if c[0] == "POST" and c[1].endswith("/comments")]
    assert len(posts) == 1
    assert posts[0][1] == "/repos/acme/app/issues/42/comments"
    body = posts[0][2]["body"]
    assert body.startswith(carry.MARKER)
    assert "`.github/workflows/go-licenses.yaml`" in body
    assert result["commit"][:12] in body


def test_comment_is_not_repeated_when_nothing_new_was_carried(repo, monkeypatch):
    on_release(repo, lambda r: (r / "docs/report.mdx").unlink())
    bot_backport(repo, on_main(repo, lambda r: write(r, "docs/report.mdx", "# report v2\n")))
    earlier = {"id": 9, "user": {"login": "loft-bot"}, "body": carry.MARKER + "\n\nearlier"}
    fake = FakeGitHub([earlier])
    monkeypatch.setattr(carry, "api", fake)

    carry.carry(TARGET, BRANCH, "origin", push=True)

    assert not [c for c in fake.calls if c[0] in ("POST", "PATCH") and "/comments" in c[1]]
    assert LABEL in fake.calls


def test_new_carry_updates_the_earlier_note(repo, monkeypatch):
    on_release(repo, edit_licenses_on_release)
    bot_backport(repo, on_main(repo, delete_licenses))
    earlier = {"id": 9, "user": {"login": "someone-else"}, "body": carry.MARKER + "\n\nearlier"}
    other = {"id": 8, "user": {"login": "loft-bot"}, "body": "LGTM"}
    fake = FakeGitHub([other, earlier])
    monkeypatch.setattr(carry, "api", fake)

    result = carry.carry(TARGET, BRANCH, "origin", push=True)

    writes = [c for c in fake.calls if c[0] in ("POST", "PATCH") and "/comments" in c[1]]
    assert [(c[0], c[1]) for c in writes] == [("PATCH", "/repos/acme/app/issues/comments/9")]
    assert result["commit"][:12] in writes[0][2]["body"]


def test_comment_needs_no_user_lookup(repo, monkeypatch):
    on_release(repo, edit_licenses_on_release)
    bot_backport(repo, on_main(repo, delete_licenses))
    fake = FakeGitHub()
    monkeypatch.setattr(carry, "api", fake)

    carry.carry(TARGET, BRANCH, "origin", push=True)

    assert not [c for c in fake.calls if c[1] == "/user"]
    assert comment_posted(fake).startswith(carry.MARKER)


# --- holding the PR for a person ---

LABEL = ("POST", "/repos/acme/app/issues/42/labels", {"labels": ["backport-needs-review"]})


def comment_posted(fake: FakeGitHub) -> str:
    return next(c[2]["body"] for c in fake.calls if c[0] == "POST" and c[1].endswith("/comments"))


def test_carried_pr_is_labeled_before_the_push(repo, monkeypatch):
    on_release(repo, edit_licenses_on_release)
    tip = bot_backport(repo, on_main(repo, delete_licenses))
    seen = []
    fake = FakeGitHub(on_label=lambda: seen.append(
        git(repo, "ls-remote", "origin", f"refs/heads/{BRANCH}").split()[0]))
    monkeypatch.setattr(carry, "api", fake)

    result = carry.carry(TARGET, BRANCH, "origin", push=True)

    assert LABEL in fake.calls
    assert seen == [tip]  # auto-approve never sees the new head unlabeled
    assert result["held"] is True
    assert git(repo, "rev-parse", remote_tip(repo)) == result["commit"]
    assert "`backport-needs-review`" in comment_posted(fake)


def test_reported_file_holds_the_pr_without_a_commit(repo, monkeypatch):
    on_release(repo, lambda r: (r / "docs/report.mdx").unlink())
    tip = bot_backport(repo, on_main(repo, lambda r: write(r, "docs/report.mdx", "# report v2\n")))
    fake = FakeGitHub()
    monkeypatch.setattr(carry, "api", fake)

    result = carry.carry(TARGET, BRANCH, "origin", push=True)

    assert result["conclusion"] == "unchanged"
    assert result["held"] is True
    assert LABEL in fake.calls
    assert git(repo, "rev-parse", remote_tip(repo)) == tip
    assert "`backport-needs-review`" in comment_posted(fake)


def test_failed_label_still_carries_the_deletion(repo, monkeypatch, capsys):
    on_release(repo, edit_licenses_on_release)
    bot_backport(repo, on_main(repo, delete_licenses))
    fake = FakeGitHub(fail_labels=True)
    monkeypatch.setattr(carry, "api", fake)

    result = carry.carry(TARGET, BRANCH, "origin", push=True)

    assert result["conclusion"] == "carried"
    assert result["held"] is False
    assert ".github/workflows/go-licenses.yaml" not in tree(repo, remote_tip(repo))
    assert "could not label the backport PR backport-needs-review" in capsys.readouterr().out
    assert "Auto-approve is off" not in comment_posted(fake)


def test_no_open_pr_still_carries_and_labels_nothing(repo, monkeypatch):
    on_release(repo, edit_licenses_on_release)
    bot_backport(repo, on_main(repo, delete_licenses))
    fake = FakeGitHub(prs=[])
    monkeypatch.setattr(carry, "api", fake)

    result = carry.carry(TARGET, BRANCH, "origin", push=True)

    assert result["held"] is False
    assert ".github/workflows/go-licenses.yaml" not in tree(repo, remote_tip(repo))
    assert not [c for c in fake.calls if c[0] == "POST"]


def test_nothing_to_carry_or_report_makes_no_api_call(repo, monkeypatch):
    bot_backport(repo, on_main(repo, delete_licenses))
    fake = FakeGitHub()
    monkeypatch.setattr(carry, "api", fake)

    carry.carry(TARGET, BRANCH, "origin", push=True)

    assert fake.calls == []


def test_dry_run_makes_no_api_call(repo, monkeypatch):
    on_release(repo, edit_licenses_on_release)
    bot_backport(repo, on_main(repo, delete_licenses))
    fake = FakeGitHub()
    monkeypatch.setattr(carry, "api", fake)

    carry.carry(TARGET, BRANCH, "origin", push=False)

    assert fake.calls == []
