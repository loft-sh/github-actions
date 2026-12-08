"""GitHub App rotation uses only the requested MCP credential and never logs secrets."""
import importlib.util
import io
import json
import sys
from pathlib import Path
from types import SimpleNamespace as Obj
from unittest.mock import Mock

import pytest

SRC = Path(__file__).resolve().parent.parent / "src" / "github_app.py"
spec = importlib.util.spec_from_file_location("github_app", SRC)
app = importlib.util.module_from_spec(spec)
spec.loader.exec_module(app)
sys.modules["github_app"] = app


def credential(name="github-pr-writer", url=app.URL, kind="static_bearer"):
    return Obj(id=name, display_name=name, auth=Obj(type=kind, mcp_server_url=url))


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("GITHUB_REPOSITORY", "loft-sh/loft-enterprise")
    now = [1000.0]
    monkeypatch.setattr(app.time, "time", lambda: now[0])
    minter = Mock(side_effect=lambda *args: ("secret-token", now[0] + 3600))
    monkeypatch.setattr(app, "mint", minter)
    api = Obj(list=Mock(return_value=[credential(), credential("linear", "https://mcp.linear.app/mcp", "mcp_oauth")]),
              update=Mock(), create=Mock())
    client = Obj(beta=Obj(vaults=Obj(credentials=api, retrieve=Mock(return_value=Obj(display_name="qa-team-flake-fixer")))))
    client.with_options = Mock(return_value=client)
    instance = app.GitHubCredential(client, "vlt", "123", "456", "PRIVATE KEY-----", "loft-sh/loft-enterprise")
    return instance, api, minter, now


@pytest.mark.parametrize("repository,vault_name", [
    ("loft-sh/loft-enterprise", "qa-team-flake-fixer"),
    ("loft-sh/vcluster-pro", "qa-team-flake-fixer-vcluster-pro"),
])
def test_repository_and_vault_pairs_allow_mint(setup, monkeypatch, repository, vault_name):
    instance, _, minter, _ = setup
    instance.repository = repository
    if repository.endswith("vcluster-pro"):
        instance.vault_id = "vlt_011Chn1FjevqD7oQqP4Ju1tP"
        monkeypatch.setitem(app.APPROVED_PROFILES, repository, dict(app.PERMISSIONS))
    monkeypatch.setenv("GITHUB_REPOSITORY", repository)
    instance.client.beta.vaults.retrieve.return_value = Obj(display_name=vault_name)
    instance.renew(force=True)
    minter.assert_called_once()


@pytest.mark.parametrize("caller,repository,vault_name", [
    ("loft-sh/loft-enterprise", "loft-sh/loft-enterprise", "qa-team-flake-fixer-vcluster-pro"),
    ("loft-sh/vcluster-pro", "loft-sh/loft-enterprise", "qa-team-flake-fixer"),
    ("", "loft-sh/loft-enterprise", "qa-team-flake-fixer"),
    ("loft-sh/other", "loft-sh/other", "qa-team-flake-fixer"),
    ("loft-sh/loft-enterprise", "loft-sh/loft-enterprise", None),
])
def test_bad_or_missing_pair_never_mints_or_updates(setup, monkeypatch, caller, repository, vault_name):
    instance, api, minter, _ = setup
    instance.repository = repository
    monkeypatch.setenv("GITHUB_REPOSITORY", caller)
    instance.client.beta.vaults.retrieve.return_value = Obj(display_name=vault_name)
    with pytest.raises(app.PairingError, match="vault-id.*matching QA vault"):
        instance.renew(force=True)
    minter.assert_not_called()
    api.update.assert_not_called()


def test_vault_lookup_failure_never_mints_or_leaks_error(setup):
    instance, api, minter, _ = setup
    instance.client.beta.vaults.retrieve.side_effect = ValueError("secret")
    with pytest.raises(app.PairingError, match="matching QA vault") as error:
        instance.renew(force=True)
    assert "secret" not in str(error.value)
    minter.assert_not_called()
    api.update.assert_not_called()


def test_initial_and_timed_refresh_preserve_other_credentials(setup):
    instance, api, minter, now = setup
    instance.renew(force=True)
    assert api.update.call_args.args == ("github-pr-writer",)
    assert api.update.call_args.kwargs == {"vault_id": "vlt", "auth": {"type": "static_bearer", "token": "secret-token"}}
    now[0] += 2699
    instance.renew()
    assert minter.call_count == 1
    now[0] += 1
    instance.renew()
    assert minter.call_count == 2
    assert api.update.call_count == 2
    api.create.assert_not_called()


def test_shorter_expiry_renews_five_minutes_early(setup):
    instance, api, minter, now = setup
    minter.side_effect = lambda *args: ("token", now[0] + 900)
    instance.renew(force=True)
    now[0] += 599
    instance.renew()
    assert api.update.call_count == 1
    now[0] += 1
    instance.renew()
    assert api.update.call_count == 2


def test_short_lifetime_never_updates(setup):
    instance, api, minter, now = setup
    minter.side_effect = lambda *args: ("token", now[0] + 300)
    with pytest.raises(app.AppError, match="lifetime"):
        instance.renew(force=True)
    api.update.assert_not_called()


@pytest.mark.parametrize("credentials", [
    [credential(), credential("other")],
    [credential(url=None), credential("other")],
    [credential(url=None), credential(url=None)],
    [credential(kind="mcp_oauth")],
    [credential(url=None, kind="mcp_oauth")],
    [credential(url="https://other.example/mcp")],
])
def test_ambiguous_or_wrong_credential_fails_closed(setup, credentials):
    instance, api, _, _ = setup
    api.list.return_value = credentials
    with pytest.raises(app.AppError):
        instance.renew(force=True)
    api.update.assert_not_called()
    api.create.assert_not_called()


def test_missing_write_only_url_matches_unique_known_name(setup):
    instance, api, _, _ = setup
    api.list.return_value = [credential(url=None), credential("linear", "https://mcp.linear.app/mcp", "mcp_oauth")]
    instance.renew(force=True)
    assert api.update.call_args.args == ("github-pr-writer",)
    api.create.assert_not_called()


def test_expiry_is_checked_again_immediately_before_update(setup):
    instance, api, _, now = setup
    def expiring_mint(*args):
        expiry = now[0] + 3600
        now[0] += 3301
        return "token", expiry
    app.mint.side_effect = expiring_mint
    with pytest.raises(app.AppError, match="lifetime"):
        instance.renew(force=True)
    api.update.assert_not_called()


def test_upstream_exception_does_not_expose_credentials(setup):
    instance, api, _, _ = setup
    api.update.side_effect = RuntimeError("PRIVATE KEY----- secret-token Authorization: Bearer secret")
    with pytest.raises(app.AppError) as error:
        instance.renew(force=True)
    assert "secret" not in str(error.value)
    assert error.value.__cause__ is None


def test_missing_github_credential_fails_without_writes(setup):
    instance, api, _, _ = setup
    api.list.return_value = [credential("linear", "https://mcp.linear.app/mcp", "mcp_oauth")]
    with pytest.raises(app.AppError, match="missing"):
        instance.renew(force=True)
    api.update.assert_not_called()
    api.create.assert_not_called()


def test_mint_requests_and_verifies_exact_repository_and_permissions(monkeypatch):
    response = {"token": "secret-token", "expires_at": "2030-01-01T00:00:00Z",
                "repositories": [{"full_name": "loft-sh/loft-enterprise"}],
                "permissions": app.PERMISSIONS}
    monkeypatch.setattr(app.subprocess, "run", lambda *a, **k: Obj(stdout=b"signature"))
    seen = []

    class Response(io.BytesIO):
        pass

    def open_request(request, timeout):
        seen.append((json.loads(request.data), timeout))
        return Response(json.dumps(response).encode())

    monkeypatch.setattr(app.urllib.request, "urlopen", open_request)
    token, _ = app.mint("123", "456", "key", "loft-sh/loft-enterprise")
    assert token == "secret-token"
    assert seen == [({"repositories": ["loft-enterprise"], "permissions": app.PERMISSIONS}, 30)]
    response["repositories"][0]["full_name"] = "other/loft-enterprise"
    with pytest.raises(app.AppError):
        app.mint("123", "456", "key", "loft-sh/loft-enterprise")
    response["repositories"][0]["full_name"] = "loft-sh/loft-enterprise"
    response["permissions"] = {**app.PERMISSIONS, "issues": "write"}
    with pytest.raises(app.AppError):
        app.mint("123", "456", "key", "loft-sh/loft-enterprise")


def test_unapproved_pro_profile_stops_before_mint(setup, monkeypatch):
    instance, api, minter, _ = setup
    instance.repository = "loft-sh/vcluster-pro"
    instance.vault_id = "vlt_011Chn1FjevqD7oQqP4Ju1tP"
    monkeypatch.setenv("GITHUB_REPOSITORY", instance.repository)
    instance.client.beta.vaults.retrieve.return_value = Obj(display_name="qa-team-flake-fixer-vcluster-pro")
    with pytest.raises(app.ProfileError):
        instance.renew(force=True)
    minter.assert_not_called()
    api.create.assert_not_called()


def enable_pro(instance, monkeypatch):
    instance.repository = "loft-sh/vcluster-pro"
    instance.vault_id = "vlt_011Chn1FjevqD7oQqP4Ju1tP"
    monkeypatch.setenv("GITHUB_REPOSITORY", instance.repository)
    monkeypatch.setitem(app.APPROVED_PROFILES, instance.repository, dict(app.PERMISSIONS))
    instance.client.beta.vaults.retrieve.return_value = Obj(display_name="qa-team-flake-fixer-vcluster-pro")


def test_create_then_update_and_ignore_archived(setup, monkeypatch):
    instance, api, _, _ = setup
    enable_pro(instance, monkeypatch)
    instance.allow_create = True
    archived = credential()
    archived.archived_at = "2026-01-01"
    api.list.side_effect = [[archived], [credential()]]
    instance.renew(force=True)
    api.create.assert_called_once_with(instance.vault_id, display_name="github-pr-writer", auth={"type": "static_bearer", "token": "secret-token", "mcp_server_url": app.URL})
    instance.renew(force=True)
    api.update.assert_called_once()


def test_create_conflict_requires_unique_exact_credential(setup, monkeypatch):
    instance, api, _, _ = setup
    enable_pro(instance, monkeypatch)
    instance.allow_create = True
    api.list.side_effect = [[], [credential()]]
    error = RuntimeError("secret")
    error.status_code = 409
    api.create.side_effect = error
    instance.renew(force=True)
    api.update.assert_called_once()


def test_create_conflict_rejects_mismatch(setup, monkeypatch):
    instance, api, _, _ = setup
    enable_pro(instance, monkeypatch)
    instance.allow_create = True
    api.list.side_effect = [[], [credential("other")]]
    error = RuntimeError("secret")
    error.status_code = 409
    api.create.side_effect = error
    with pytest.raises(app.AppError):
        instance.renew(force=True)
    api.update.assert_not_called()
