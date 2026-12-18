# Backport carry deletions

Deletes, on a backport branch, the files the source change deletes but a
conflicted cherry-pick kept.

Callers of [`backport.yaml`](../../../docs/workflows/backport.md) set
`commitConflicts: true` in `.backportrc.json`, so the backport tool commits a
conflicted cherry-pick as it stands and leaves the conflict to the PR. A text
conflict leaves markers, which `conflict-check` finds. A modify/delete conflict
does not: when the source change deletes a file the release branch has changed,
git keeps the release branch's copy, `git add --all` stages it, and the backport
PR keeps a file the source deleted with nothing to flag it. loft-enterprise
#10230 deleted `.github/workflows/go-licenses.yaml`, and its release-4.11
backport #10252 kept it (DEVOPS-2324).

## What it does

For every commit the backport branch adds over its target, it reads the two
lines the cherry-pick records in the commit message:
`(cherry picked from commit <sha>)` and the `# Conflicts:` list. A conflicted
path is deleted when all of these hold:

- the source commit deleted it: its first parent has the path, it does not;
- the branch's last source commit does not have it either, so a later commit of
  the same change did not bring it back;
- the branch tip still has it;
- no commit after the conflicted one touched it, so nobody kept it on purpose.

The paths go in one commit, `fix(backport): delete the files the source change
deletes`, by `github-actions[bot]`, pushed to the backport branch. The commit is
built on a temporary index, so the job's working tree and checked-out branch are
not touched. A comment on the backport PR names the files and the commit, and
says to revert the commit if the release line still needs one of them.

A conflicted path the release branch did not have before the backport, but the
branch tip has, is the other side of the same conflict: the release branch had
deleted the file and the source change modifies it, so git kept the source's
copy. Which side is right needs a person, so the action only reports it, with a
warning and in the same PR comment.

In both cases the backport PR gets the `backport-needs-review` label, added
before the push. [`auto-approve-bot-prs`](../auto-approve-bot-prs/README.md)
never approves a PR with that label, so a person checks the change or the
reported file before the PR merges. If the label cannot be added, the deletion
is still pushed, with a warning to review the PR by hand: it only does what the
source change does.

A second run finds nothing to delete and changes nothing; adding the label
again is a no-op. The PR comment is posted once and updated only when a run makes a new commit. The action never
fails the job: every failure path ends with `conclusion=failed`, a one-line
`reason` and exit 0.

## In the backport workflow

[`backport.yaml`](../../../docs/workflows/backport.md) runs it in the backport
job right after the cherry-picks, for every `backport-to-*` label. A label with
no backport branch, such as a legacy line, is skipped.

[`backport-fix-imports`](../backport-fix-imports/README.md) runs the same script
first, on its one branch. That is the path that reaches `backport/v1`, the
late-label workflow, whose file is frozen but which loads
`backport-fix-imports` at its floating tag. On a branch already carried it finds
nothing.

## Usage

```yaml
- uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
  with:
    fetch-depth: 0
    persist-credentials: false

- id: carry
  uses: loft-sh/github-actions/.github/actions/backport-carry-deletions@backport-carry-deletions/v1
  with:
    target-branches: '["release-4.11", "release-4.12"]'
    pr-number: '10230'
    github-token: ${{ secrets.GH_ACCESS_TOKEN }}

- env:
    CONCLUSION: ${{ steps.carry.outputs.conclusion }}
    REASON: ${{ steps.carry.outputs.reason }}
  run: echo "$CONCLUSION: $REASON"
```

The runner needs `python3` and `git`. The source commits are fetched by id when
the checkout lacks them. Pushing with a PAT, rather than `GITHUB_TOKEN`, is what
makes the deletion commit trigger the backport PR's CI.

<!-- AUTO-DOC-INPUT:START - Do not remove or modify this section -->

|      INPUT      |  TYPE  | REQUIRED | DEFAULT  |                                                                                                                  DESCRIPTION                                                                                                                   |
|-----------------|--------|----------|----------|------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| backport-branch | string |  false   |          |                                                                                 The backport branch of target-branch, instead <br>of the one pr-number names.                                                                                  |
|  github-token   | string |   true   |          | Token with contents write on the <br>repository, to fetch and push the <br>backport branch, and pull-requests write, to <br>label and comment on the backport <br>PR. Supplied to git through the <br>environment, never argv or .git/config.  |
|    pr-number    | string |  false   |          |                                                                                                       Number of the source pull request.                                                                                                       |
|      push       | string |  false   | `"true"` |                                                                                false builds the commit without pushing, <br>labeling or commenting (dry run).                                                                                  |
|  target-branch  | string |  false   |          |                                                                                                One release branch, instead of target-branches.                                                                                                 |
| target-branches | string |  false   |  `"[]"`  |           JSON array of release branches the <br>backport targets, e.g. ["release-4.11"]. With pr-number, <br>each branch is backport/<target>/pr-<pr-number>, or its <br>multi-commit form. Ignored when target-branch is <br>set.            |

<!-- AUTO-DOC-INPUT:END -->

<!-- AUTO-DOC-OUTPUT:START - Do not remove or modify this section -->

|   OUTPUT   |  TYPE  |                                                                                                                DESCRIPTION                                                                                                                 |
|------------|--------|--------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------|
| conclusion | string | carried (a commit deleted files on at least one branch), unchanged (nothing to carry), skipped (no backport branch, or missing input) <br>or failed. With several branches the <br>first of failed, carried, unchanged, skipped <br>wins.  |
|   reason   | string |                                                                                                      One-line explanation per branch.                                                                                                      |
|   result   | string |                            JSON array with one object per <br>branch: target, branch, conclusion, reason, and <br>when it ran, deleted (paths), review <br>(paths the release branch had deleted) and commit.                              |

<!-- AUTO-DOC-OUTPUT:END -->

## Testing

```bash
make test-backport-carry-deletions
```

Runs the pytest suite in `test/` against throwaway git repos pushed to a local
bare remote. Each scenario cherry-picks the way the backport tool does with
`commitConflicts` (`git cherry-pick -x`, `git add --all`,
`git commit --no-edit`): the reported modify/delete case, clean deletions, text
conflicts with markers, a deletion a later source commit undoes, a file changed
after the pick, a file the release branch had deleted, re-runs and the PR
comment. No network and no tokens.
