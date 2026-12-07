import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

spec = importlib.util.spec_from_file_location("refresh_github", Path(__file__).parents[1] / "src/refresh_github.py")
refresh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(refresh)


def test_renews_once_without_creating_session(monkeypatch):
    client = Mock()
    credential = Mock()
    factory = Mock(return_value=credential)
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=Mock(return_value=client)))
    monkeypatch.setitem(sys.modules, "github_app", SimpleNamespace(GitHubCredential=factory))
    for name, value in {"INPUT_VAULT_ID": "vault", "INPUT_GITHUB_APP_ID": "123", "INPUT_GITHUB_APP_INSTALLATION_ID": "456", "INPUT_GITHUB_APP_PRIVATE_KEY": "key", "INPUT_GITHUB_APP_REPOSITORY": "owner/repo"}.items():
        monkeypatch.setenv(name, value)
    assert refresh.main() == 0
    factory.assert_called_once_with(client, "vault", "123", "456", "key", "owner/repo")
    credential.renew.assert_called_once_with(force=True)
    client.beta.sessions.create.assert_not_called()


@pytest.mark.parametrize("stage", ["Anthropic client", "GitHubCredential build", "renew"])
def test_failure_reports_stage_and_class_without_message(monkeypatch, capsys, stage):
    failure = ValueError("secret body")
    client = Mock(side_effect=failure if stage == "Anthropic client" else None)
    credential = Mock()
    credential.renew.side_effect = failure if stage == "renew" else None
    factory = Mock(return_value=credential, side_effect=failure if stage == "GitHubCredential build" else None)
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=client))
    monkeypatch.setitem(sys.modules, "github_app", SimpleNamespace(GitHubCredential=factory))
    assert refresh.main() == 1
    assert capsys.readouterr().err == f"::error::GitHub MCP credential refresh failed at {stage}: ValueError\n"


def test_wrapped_http_failure_reports_status_without_body(monkeypatch, capsys):
    from urllib.error import HTTPError

    def renew(**kwargs):
        try:
            raise HTTPError("https://secret", 403, "secret body", {}, None)
        except HTTPError:
            raise RuntimeError("wrapper secret") from None

    credential = Mock()
    credential.renew.side_effect = renew
    monkeypatch.setitem(sys.modules, "anthropic", SimpleNamespace(Anthropic=Mock()))
    monkeypatch.setitem(sys.modules, "github_app", SimpleNamespace(GitHubCredential=Mock(return_value=credential)))
    assert refresh.main() == 1
    assert capsys.readouterr().err == "::error::GitHub MCP credential refresh failed at renew: HTTPError, HTTP status 403\n"
