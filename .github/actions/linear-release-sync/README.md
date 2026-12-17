# Linear Release Sync

A GitHub Action that syncs Linear issues to the "Released" state when a GitHub release is published. It finds all PRs between two releases, extracts Linear issue IDs from PR descriptions, and moves matching issues from "Ready for Release" to "Released".

## Features

- Fetches all team keys from Linear to filter false positive issue IDs (e.g. `pr-3354`, `snap-1`)
- Drops IDs whose number is `0` or starts with a zero (e.g. the StatefulSet ordinal `pod-0`, where `POD` is a real team key), since Linear issue numbers start at 1
- Extracts Linear issue IDs from PR descriptions (e.g., `ENG-1234`, `DEVOPS-471`)
- Ignores IDs that directly follow a letter, digit or `-`, such as the project ID `P-ENGVML-1559` or the slug in a Linear URL
- Strict time-based filtering: only includes PRs merged before the release was published
- Moves issues from "Ready for Release" to "Released" state (only issues in that state are moved)
- Adds release comments with version and date
- For stable releases on already-released issues, adds "Now available in stable release" comments
- For stable releases, comments on shipped issues regardless of status: an issue whose PRs are in the release but which is not in "Ready for Release" (e.g. moved back to "In Progress" by a follow-up docs PR) gets a status-neutral "Shipped in `<tag>`" comment and is left in place, so the shipment is tracked without claiming the issue is done. Prereleases stay quiet to avoid re-commenting per RC, and the comment is deduplicated per tag (DEVOPS-1099)
- Classifies a release as stable from the tag name: a tag with no semver prerelease component (e.g. `v0.34.4`) or one beginning with `patch` (e.g. `v0.28.2-patch.1`) is treated as a real release and syncs, while `-rc`/`-alpha`/`-beta`/`-dev`/`-pre`/`-next` tags are prereleases and are skipped. The tag is used rather than GitHub's `prerelease` flag because that flag is human-set and a release is often published as a prerelease first and promoted to stable later
- Skips CVE issues automatically
- Skips archived issues, since Linear rejects comments on them (released backport copies are archived routinely); a mutation failure on a live issue still fails the run
- Skips issues whose team has no released state (e.g. Customer Engineering ends at Done); an issue in "Ready for Release" there still fails the run, since its team or `released-state-name` is misconfigured
- For a stable patch release of `loft-enterprise` (pipeline "vCluster Platform") or `vcluster-pro` (pipeline "vCluster"), moves the "Announce in #customer-engineering" task under the release's "`<pipeline>` vX.Y.Z Post Release Activities" checklist to the team's "In Progress" state, looked up by name since a lower-position started state such as "Parked" reads as on hold. That start is what makes linear-webhook-service post the customer announcement (rule R8). The task must be attached to that release, matched the way R8 matches it, since R8 announces the attached release: a task moved to the next release, or one whose checklist title omits the pipeline and could mean either product, is left alone with a warning. Draft releases are never announced. A task that is already started, completed or canceled is left alone. If more than one task matches (a duplicated checklist), none is started, so the announcement cannot post twice; the warning names the tasks. A missing task or a failed lookup logs a warning naming the manual remedy and never fails the sync. Minor releases (`X.Y.0`) and prereleases are skipped (DEVOPS-1960)
- Supports dry-run mode for previewing changes

## Usage

Add to your release workflow:

```yaml
sync_linear:
  if: ${{ !contains(needs.publish.outputs.semver_parsed, '-next') }}
  needs: [publish]
  runs-on: ubuntu-latest
  steps:
    - name: Sync Linear issues
      uses: loft-sh/github-actions/.github/actions/linear-release-sync@linear-release-sync/v1
      with:
        release-tag: ${{ needs.publish.outputs.release_version }}
        repo-name: vcluster
        github-token: ${{ secrets.GH_ACCESS_TOKEN }}
        linear-token: ${{ secrets.LINEAR_TOKEN }}
```

## Inputs

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|            INPUT             |  TYPE  | REQUIRED |        DEFAULT        |                                      DESCRIPTION                                      |
|------------------------------|--------|----------|-----------------------|---------------------------------------------------------------------------------------|
|            debug             | string |  false   |       `"false"`       |                                 Enable debug logging                                  |
|           dry-run            | string |  false   |       `"false"`       |                       Preview changes without modifying Linear                        |
|         github-token         | string |   true   |                       |                 GitHub token with read access to <br>the repository                   |
|       linear-projects        | string |  false   |                       | Comma-separated list of Linear project names <br>to process (optional, default: all)  |
|         linear-teams         | string |  false   |                       |  Comma-separated list of Linear team names <br>to process (optional, default: all)    |
|         linear-token         | string |   true   |                       |                         Linear API token for updating issues                          |
|         previous-tag         | string |  false   |                       |                 The previous release tag (auto-detected if not set)                   |
| ready-for-release-state-name | string |  false   | `"Ready for Release"` |            The Linear workflow state name for <br>issues ready to release             |
|         release-tag          | string |   true   |                       |                     The tag of the new release <br>(e.g. v1.2.0)                      |
|     released-state-name      | string |  false   |     `"Released"`      |                The Linear workflow state name for <br>released issues                 |
|          repo-name           | string |   true   |                       |                              The GitHub repository name                               |
|          repo-owner          | string |  false   |      `"loft-sh"`      |                          The GitHub owner of the repository                           |
|       strict-filtering       | string |  false   |       `"true"`        |      Only include PRs merged before the <br>release was published (recommended)       |

<!-- AUTO-DOC-INPUT:END -->

## Development

### Testing

Run the included unit tests:

```bash
make test-linear-release-sync
```

### Building locally

```bash
make build-linear-release-sync
```

### Releasing

The action runs a pre-built binary downloaded from a GitHub release at runtime (no Go toolchain needed in consumer workflows). The `release-linear-release-sync.yaml` workflow builds the binary and attaches it to a GitHub release.

**New major/minor version** (e.g. first release, or `v2`):

```bash
git tag linear-release-sync/v1
git push origin linear-release-sync/v1
```

This triggers the workflow automatically via `on: push: tags`.

**Update an existing version** (e.g. rebuild `v1` after a source change):

After a pull request that changes this action merges to `main`, the "Advance action tags" workflow moves `linear-release-sync/v1` to the merge commit, dispatches `release-linear-release-sync.yaml` against it and waits for the build. Nothing else is needed. Builds of the tag run one at a time, and a build whose commit is no longer the tag's commit does not upload, so the newest build always publishes last.

To rebuild by hand, either move the tag yourself, which triggers the workflow through `on: push: tags` for the tag's commit:

```bash
git tag -f linear-release-sync/v1 <commit>
git push origin refs/tags/linear-release-sync/v1 --force
```

or dispatch the workflow, which builds the ref it is dispatched against:

```bash
gh workflow run release-linear-release-sync.yaml --ref linear-release-sync/v1 -f tag=linear-release-sync/v1
```

A tag pushed by a workflow with its own `GITHUB_TOKEN` does not trigger `on: push: tags`, because GitHub starts no workflow from that token's events except `workflow_dispatch` and `repository_dispatch`. Either way, the binary and checksum are uploaded to the existing release with `--clobber`.
