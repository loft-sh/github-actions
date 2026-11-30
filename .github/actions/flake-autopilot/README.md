# flake-autopilot

The scripts of the QA flake autopilot, used by the reusable workflows [`flake-autopilot.yaml`, `flake-autopilot-verify.yaml`, `flake-autopilot-merged.yaml` and `flake-autopilot-refresh.yaml`](../../../docs/workflows/flake-autopilot.md). The action is a composite that sets `AUTOPILOT` to this directory for the steps of the job after it; the workflows use it at the `flake-autopilot/v1` tag, so the scripts arrive with the action and the tag is what callers pin.

| File | Role |
|---|---|
| `fetch-report.sh` | Resolves the nightly run and downloads its Ginkgo report |
| `refresh-token.sh` | Keeps a fresh identity token for the agents' workspace during a session |
| `scripts/collect_nightly.py` | Classifies the failed specs against the last 14 nightlies; holds the repository settings |
| `scripts/select_groups.py` | Groups the failed specs by feature and picks the groups to fix |
| `scripts/known_issues.py` | Looks up the Linear issues and earlier bot PRs for the specs |
| `scripts/rerun_specs.py` | Reruns a group's specs on fresh clusters through the e2e workflow |
| `scripts/agent_input.py`, `revise_input.py`, `ticket_pick.py` | Build the fixer's input for a nightly, a revision and a ticket pick |
| `scripts/agent_result.py` | Records the fixer's answer and labels the PR it opened |
| `scripts/verify_fix.py` | Lints, reruns the feature and hands over or revises a draft PR |
| `scripts/ticket_spec.py`, `ticket_group.py`, `ticket_verdict.py`, `linear_ticket.py` | The ticket mode: from a Linear ticket to an answer on it |
| `scripts/release_line.py` | Release-branch runs: what the tested commit has and lacks |
| `scripts/slack_thread.py` | Replies in the nightly's Slack thread |
| `scripts/output-schema.json`, `pick-schema.json` | The answers the agents must return |

Every repository-specific value is a setting (`FLAKE_AUTOPILOT_*`, read by `collect_nightly.setting`) that the workflows take as inputs. Tests: `make test-flake-autopilot`.

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->
No inputs.
<!-- AUTO-DOC-INPUT:END -->

## Outputs

<!-- AUTO-DOC-OUTPUT:START - Do not remove or modify this section -->
No outputs.
<!-- AUTO-DOC-OUTPUT:END -->
