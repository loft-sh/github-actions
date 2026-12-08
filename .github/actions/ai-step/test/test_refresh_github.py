import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).parents[1] / "src"))
spec = importlib.util.spec_from_file_location("refresh_github", Path(__file__).parents[1] / "src/refresh_github.py")
refresh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(refresh)


def test_renews_once_without_creating_session(monkeypatch):
    client = Mock()
    credential = Mock()
    factory = Mock(return_value=credential)
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=Mock(return_value=client)))
    monkeypatch.setattr(refresh, "GitHubCredential", factory)
    for name, value in {"INPUT_VAULT_ID": "vault", "INPUT_GITHUB_APP_ID": "123", "INPUT_GITHUB_APP_INSTALLATION_ID": "456", "INPUT_GITHUB_APP_PRIVATE_KEY": "key", "INPUT_GITHUB_APP_REPOSITORY": "owner/repo"}.items():
        monkeypatch.setenv(name, value)
    assert refresh.main() == 0
    factory.assert_called_once_with(client, "vault", "123", "456", "key", "owner/repo", allow_create=False)
    credential.renew.assert_called_once_with(force=True)
    client.beta.sessions.create.assert_not_called()


def test_failure_does_not_print_exception(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=Mock(side_effect=ValueError("secret"))))
    monkeypatch.setattr(refresh, "GitHubCredential", Mock())
    assert refresh.main() == 1
    assert "secret" not in capsys.readouterr().err


def test_pairing_failure_names_remedy(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=Mock()))
    monkeypatch.setattr(refresh, "GitHubCredential", Mock(side_effect=refresh.PairingError("set vault-id to matching QA vault")))
    assert refresh.main() == 1
    assert "set vault-id to matching QA vault" in capsys.readouterr().err


def fail_renew(monkeypatch, error):
    credential = Mock(stage="mint")
    credential.renew.side_effect = error
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=Mock()))
    monkeypatch.setattr(refresh, "GitHubCredential", Mock(return_value=credential))


def test_wrapped_http_error_uses_code_and_preserves_stage(monkeypatch, capsys):
    from urllib.error import HTTPError

    def renew(**kwargs):
        try:
            raise HTTPError("https://secret", 403, "secret body", {}, None)
        except HTTPError:
            raise RuntimeError("wrapper secret") from None

    fail_renew(monkeypatch, renew)
    assert refresh.main() == 1
    assert capsys.readouterr().err == "::error::GitHub MCP credential refresh failed at mint: HTTPError status=403\n"


@pytest.mark.parametrize("status", [99, 600, True, "403", None])
def test_invalid_status_is_omitted(monkeypatch, capsys, status):
    error = ValueError("secret")
    error.status_code = status
    fail_renew(monkeypatch, error)
    assert refresh.main() == 1
    assert capsys.readouterr().err == "::error::GitHub MCP credential refresh failed at mint: ValueError\n"


@pytest.mark.parametrize("status", [100, 599])
def test_valid_status_boundaries_are_reported(monkeypatch, capsys, status):
    error = ValueError("secret")
    error.status_code = status
    fail_renew(monkeypatch, error)
    assert refresh.main() == 1
    assert capsys.readouterr().err == f"::error::GitHub MCP credential refresh failed at mint: ValueError status={status}\n"


def test_invalid_exception_name_is_omitted(monkeypatch, capsys):
    error = type("secret\n::error::injected", (Exception,), {})()
    fail_renew(monkeypatch, error)
    assert refresh.main() == 1
    assert capsys.readouterr().err == "::error::GitHub MCP credential refresh failed at mint: Exception\n"


def test_cyclic_exception_context_terminates(monkeypatch, capsys):
    error = ValueError("secret")
    other = RuntimeError("secret")
    error.__context__ = other
    other.__context__ = error
    fail_renew(monkeypatch, error)
    assert refresh.main() == 1
    assert capsys.readouterr().err == "::error::GitHub MCP credential refresh failed at mint: ValueError\n"
