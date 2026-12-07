# SPDX-License-Identifier: Apache-2.0
"""Refresh the GitHub MCP bearer without creating an agent session."""
import os
import re
import sys


def main():
    stage = "imports"
    try:
        from anthropic import Anthropic
        from github_app import GitHubCredential

        stage = "Anthropic client"
        client = Anthropic(default_headers={"anthropic-beta": "managed-agents-2026-04-01"})
        stage = "GitHubCredential build"
        credential = GitHubCredential(
            client, os.environ.get("INPUT_VAULT_ID", ""),
            os.environ.get("INPUT_GITHUB_APP_ID", ""),
            os.environ.get("INPUT_GITHUB_APP_INSTALLATION_ID", ""),
            os.environ.get("INPUT_GITHUB_APP_PRIVATE_KEY", ""),
            os.environ.get("INPUT_GITHUB_APP_REPOSITORY", ""),
        )
        stage = "renew"
        credential.renew(force=True)
    except Exception as error:
        # SDK and API errors can contain credentials. Never print their details.
        # GitHubCredential wraps failures with ``from None``; inspect only metadata.
        seen = set()
        while error.__context__ is not None and id(error) not in seen:
            seen.add(id(error))
            error = error.__context__
        name = type(error).__name__
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            name = "Exception"
        status = getattr(error, "status_code", None)
        if type(status) is not int:
            status = getattr(error, "code", None)
        status_text = f", HTTP status {status}" if type(status) is int and 100 <= status <= 599 else ""
        print(f"::error::GitHub MCP credential refresh failed at {stage}: {name}{status_text}", file=sys.stderr)
        return 1
    print("GitHub MCP credential refreshed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
