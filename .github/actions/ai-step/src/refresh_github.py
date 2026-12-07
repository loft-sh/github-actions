# SPDX-License-Identifier: Apache-2.0
"""Refresh the GitHub MCP bearer without creating an agent session."""
import os
import sys

from github_app import GitHubCredential, PairingError


def main():
    credential = None
    try:
        from anthropic import Anthropic

        client = Anthropic(default_headers={"anthropic-beta": "managed-agents-2026-04-01"})
        credential = GitHubCredential(
            client, os.environ.get("INPUT_VAULT_ID", ""),
            os.environ.get("INPUT_GITHUB_APP_ID", ""),
            os.environ.get("INPUT_GITHUB_APP_INSTALLATION_ID", ""),
            os.environ.get("INPUT_GITHUB_APP_PRIVATE_KEY", ""),
            os.environ.get("INPUT_GITHUB_APP_REPOSITORY", ""),
            allow_create=os.environ.get("INPUT_ALLOW_CREATE", "false") == "true",
        )
        credential.renew(force=True)
    except PairingError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    except Exception as error:
        # SDK and API errors can contain credentials. Never print their details.
        stage = credential.stage if credential is not None else "initialization"
        root = error
        while root.__context__ is not None:
            root = root.__context__
        status = getattr(root, "status_code", None)
        detail = f" status={status}" if type(status) is int else ""
        print(f"::error::GitHub MCP credential refresh failed at {stage}: {type(root).__name__}{detail}", file=sys.stderr)
        return 1
    print("GitHub MCP credential refreshed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
