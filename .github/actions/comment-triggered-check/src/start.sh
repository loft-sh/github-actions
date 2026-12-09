#!/usr/bin/env bash
# start mode: decide whether this comment is a command we should act on, and if
# so open a check-run on the pull request's head commit.
#
# Two API calls for a same-repository PR, and one extra permission lookup for
# an allowed fork. Deduplicating repeated commands is left to the
# caller's `concurrency` group (see the README): GitHub already supersedes an
# older run for the same key, and a superseded job still runs the caller's
# `always()` finish job, which closes its check. Doing it here instead meant
# listing checks, resolving the run behind each one, and closing orphans, which
# is three more calls and a state machine whose failure modes all end in
# starting a duplicate build.
#
# Inputs (env):
#   INPUT_COMMAND             command word to match, e.g. "/test-e2e"
#   INPUT_COMMENT_BODY        github.event.comment.body
#   INPUT_COMMENT_AUTHOR      github.event.comment.user.login
#   INPUT_AUTHOR_ASSOCIATION  github.event.comment.author_association
#   INPUT_ALLOW_FORKS         whether write-level commenters may run fork code
#   INPUT_RUN_ATTEMPT         attempt number of this workflow run (github.run_attempt)
#   INPUT_PR_NUMBER           github.event.issue.number
#   INPUT_REPO                owner/name
#   INPUT_CHECK_NAME_PREFIX   prefix for the check-run name
#   INPUT_PARSE_FOCUS         whether to split an optional --focus argument
#   INPUT_PARSE_REPEAT        whether to accept --repeat N
#   INPUT_PARSE_RUNS          whether to accept --runs N
#   INPUT_PARSE_TIMEOUT       whether to accept --timeout N minutes
#   INPUT_MAX_REPEAT          maximum extra repeats, 1 to 10
#   INPUT_MAX_RUNS            maximum independent runs, 1 to 5
#   INPUT_ALLOWED_TARGETS     whitespace-separated accepted target values
#   INPUT_LABELFILTER_BIN     path to the Ginkgo label filter checker; empty skips the check
#   INPUT_TARGET_NAME         target represented by this action invocation;
#                             setting it enables --target parsing
#   INPUT_RUN_ID              github.run_id, used for the details link
#   INPUT_SERVER_URL          github.server_url
#   GH_TOKEN                  token for gh
#   INPUT_APP_TOKEN           optional GitHub App token for the check-run create
#   INPUT_FINISH_WORKFLOW     workflow file that runs finish for this command
#   INPUT_REPLY               whether to post a reply that links the runs
#   INPUT_COMMENT_ID          github.event.comment.id, which the reply answers
#   INPUT_RUN_LABEL           short name for this invocation's runs in the reply
set -euo pipefail

# shellcheck source=.github/actions/comment-triggered-check/src/lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/lib.sh"
# shellcheck source=.github/actions/comment-triggered-check/src/reply.sh
source "$(dirname "${BASH_SOURCE[0]}")/reply.sh"

command_word="${INPUT_COMMAND:-/test-e2e}"
comment_body="${INPUT_COMMENT_BODY:-}"
comment_author="${INPUT_COMMENT_AUTHOR:-}"
association="${INPUT_AUTHOR_ASSOCIATION:-}"
allow_forks="${INPUT_ALLOW_FORKS:-false}"
run_attempt="${INPUT_RUN_ATTEMPT:-1}"
pr_number="${INPUT_PR_NUMBER:-}"
repo="${INPUT_REPO:?INPUT_REPO required}"
prefix="${INPUT_CHECK_NAME_PREFIX:-e2e}"
run_id="${INPUT_RUN_ID:-}"
server_url="${INPUT_SERVER_URL:-https://github.com}"
parse_focus="${INPUT_PARSE_FOCUS:-false}"
parse_repeat="${INPUT_PARSE_REPEAT:-false}"
parse_runs="${INPUT_PARSE_RUNS:-false}"
parse_timeout="${INPUT_PARSE_TIMEOUT:-false}"
# Validate caller configuration before any check or comment can be changed.
max_repeat="${INPUT_MAX_REPEAT-10}"
max_runs="${INPUT_MAX_RUNS-5}"
if [[ -n "$(count_error "$max_repeat" "$REPEAT_MAX")" ]]; then
  echo "::error::max-repeat must be a whole number from 1 to ${REPEAT_MAX}"
  exit 1
fi
if [[ -n "$(count_error "$max_runs" "$RUNS_MAX")" ]]; then
  echo "::error::max-runs must be a whole number from 1 to ${RUNS_MAX}"
  exit 1
fi
REPEAT_MAX="$((10#$max_repeat))"
RUNS_MAX="$((10#$max_runs))"
allowed_targets="$(normalize_filter "${INPUT_ALLOWED_TARGETS-}")"
target_name="${INPUT_TARGET_NAME:-}"
want_reply="${INPUT_REPLY:-false}"
comment_id="${INPUT_COMMENT_ID:-}"
LABELFILTER_BIN="${INPUT_LABELFILTER_BIN:-}"
run_label="${INPUT_RUN_LABEL:-}"
parse_target=false
if [[ -n "$target_name" ]]; then
  parse_target=true
fi

matched=false
args=""
filter=""
focus=""
target=""
repeat=""
runs_json="[]"
should_run=false
reason=""
reason_title=""
reason_guidance=""
head_sha=""
head_ref=""
base_ref=""
is_fork=""
concurrency_key=""
name=""
check_run_id=""

# Emitted on every path, so a caller never reads an undefined output.
finish_and_exit() {
  refusal_details "$reason" "$command_word" "$allowed_targets"
  reason_title="$REFUSAL_TITLE"
  reason_guidance="$REFUSAL_GUIDANCE"
  emit "matched" "$matched"
  emit "args" "$args"
  emit "filter" "$filter"
  emit "focus" "$focus"
  emit "target" "$target"
  emit "repeat" "$repeat"
  emit "runs" "$runs_json"
  emit "timeout" "${REQUEST_TIMEOUT:-}"
  emit "should-run" "$should_run"
  emit "reason" "$reason"
  emit "reason-title" "$reason_title"
  emit "reason-guidance" "$reason_guidance"
  emit "head-sha" "$head_sha"
  emit "head-ref" "$head_ref"
  emit "base-ref" "$base_ref"
  emit "is-fork" "$is_fork"
  emit "concurrency-key" "$concurrency_key"
  emit "check-name" "$name"
  emit "check-run-id" "$check_run_id"
  exit 0
}

# gh_json <path> — body on stdout, non-zero when the call failed.
# Deliberately does NOT collapse a failure into an empty object: every caller
# here has to tell "the API answered" apart from "we have no idea", because
# guessing in the second case is how a command silently does the wrong thing.
gh_json() {
  local body
  body="$(gh api "$@" 2>/dev/null)" || return 1
  printf '%s' "$body"
}


# --- 1. Is this a command at all? -------------------------------------------
# The workflow fires on every comment in the repository, so this is the path
# almost every invocation takes. Stay quiet, and touch no API.
if ! args="$(parse_command "$command_word" "$comment_body")"; then
  echo "comment is not a ${command_word} command, nothing to do"
  args=""
  finish_and_exit
fi
matched=true

if [[ -z "$pr_number" ]]; then
  reason="not-a-pull-request"
  echo "::notice::${command_word} is only available on pull requests"
  finish_and_exit
fi

parse_request "$args" "$parse_focus" "$parse_target" "$allowed_targets" "$parse_repeat" "$parse_runs" "$parse_timeout"
filter="$REQUEST_FILTER"
focus="$REQUEST_FOCUS"
target="$REQUEST_TARGET"
repeat="$REQUEST_REPEAT"
run_count="${REQUEST_RUNS:-1}"
if [[ -n "$REQUEST_ERROR" ]]; then
  reason="$REQUEST_ERROR"
  case "$reason" in
    malformed-focus)
      echo "::notice::${command_word} needs a non-empty value after --focus"
      ;;
    malformed-target)
      echo "::notice::${command_word} needs exactly one value after --target"
      ;;
    invalid-target)
      echo "::notice::${command_word} target '${target}' is not one of: ${allowed_targets}"
      ;;
    *repeat*|*runs*|*timeout*)
      echo "::notice::${command_word} --repeat takes 1 to ${REPEAT_MAX}, --runs 1 to ${RUNS_MAX}, and --timeout takes 1 to ${TIMEOUT_MAX} minutes: ${args}"
      ;;
  esac
  finish_and_exit
fi

# The caller may invoke the action once per independently dispatched target.
# A valid explicit target that belongs to another invocation is a quiet
# selection result, not an authorization or parsing failure, and must not touch
# the API or open a check that nothing will finish.
if [[ -n "$target" && -n "$target_name" && "$target" != "$target_name" ]]; then
  reason="target-not-selected"
  echo "::notice::${command_word} selected ${target}, not ${target_name}"
  finish_and_exit
fi

if [[ -z "$filter" ]]; then
  reason="empty-filter"
  echo "::notice::${command_word} needs a label filter, for example \`${command_word} snapshots\`"
  finish_and_exit
fi

# Refused here rather than by the caller, so a filter that would escape the
# caller's guards never reaches a dispatch or a check-run.
if ! filter_is_balanced "$filter"; then
  reason="malformed-filter"
  echo "::notice::${command_word} filter has unbalanced parentheses: ${filter}"
  finish_and_exit
fi

# Some targets run Ginkgo on the bare filter, others on `(<filter>) && ...`, so both must parse.
if ! filter_parse_error "$filter"; then
  reason="malformed-filter"
  FILTER_REFUSAL="syntax"
  echo "::notice::${command_word} filter cannot be parsed by Ginkgo: ${FILTER_PARSE_ERROR}"
  finish_and_exit
fi
if ! filter_parse_error "($filter)"; then
  reason="malformed-filter"
  FILTER_REFUSAL="unclosed-regex"
  echo "::notice::${command_word} filter cannot be parsed by Ginkgo inside parentheses: ${FILTER_PARSE_ERROR}"
  finish_and_exit
fi

# --- 2. Authorize the commenter ---------------------------------------------
# From the event payload, so no API call and no token scope to get wrong. It is
# coarser than the collaborator endpoint: a read-only collaborator reads as
# COLLABORATOR and would pass. For a same-repository pull request the cost of
# that is runner time, not access. Forks get the precise check in step 3.
if ! is_authorized_association "$association"; then
  reason="insufficient-permission"
  echo "::notice::${comment_author} (${association:-unknown}) cannot run ${command_word}; it needs repository access"
  finish_and_exit
fi

# --- 3. Resolve the pull request --------------------------------------------
# The event carries no head SHA and no base ref: an issue_comment run is on the
# default branch, so both have to come from the API. Getting the base ref wrong
# is not cosmetic. A caller resolving an OSS chart branch from it would pair a
# PR-head image with a main-line chart (ENGQA-1088).
if ! pr_json="$(gh_json "repos/${repo}/pulls/${pr_number}")"; then
  reason="pull-request-unreadable"
  echo "::warning::could not read ${repo}#${pr_number}; not starting a run"
  finish_and_exit
fi

head_sha="$(printf '%s' "$pr_json" | jq -r '.head.sha // ""')"
# The branch name, not just the commit. A caller that hands the work to a
# non-privileged run needs it: `gh workflow run --ref` takes a branch or tag,
# never a SHA.
head_ref="$(printf '%s' "$pr_json" | jq -r '.head.ref // ""')"
base_ref="$(printf '%s' "$pr_json" | jq -r '.base.ref // ""')"
head_repo="$(printf '%s' "$pr_json" | jq -r '.head.repo.full_name // ""')"
pr_state="$(printf '%s' "$pr_json" | jq -r '.state // ""')"

if [[ -z "$head_sha" || -z "$head_ref" || -z "$base_ref" ]]; then
  reason="pull-request-unreadable"
  echo "::warning::${repo}#${pr_number} returned no head SHA, head ref or base ref; not starting a run"
  finish_and_exit
fi

if [[ "$pr_state" != "open" ]]; then
  reason="pull-request-closed"
  echo "::notice::${repo}#${pr_number} is ${pr_state}; not starting a run"
  finish_and_exit
fi

# Fork support is explicit. The association is not enough here: COLLABORATOR
# may be read-only, while running fork code requires maintainer approval.
if [[ "$head_repo" != "$repo" ]]; then
  is_fork=true
  if [[ "$allow_forks" != "true" ]]; then
    reason="fork"
    echo "::notice::${command_word} is not available on pull requests from forks"
    finish_and_exit
  fi

  # A re-run replays the old comment but resolves the head again, so it would
  # test whatever the fork pushed since, approved by nobody. A new comment is a
  # new approval of the PR as it is now.
  if [[ "$run_attempt" != "1" ]]; then
    reason="rerun-not-allowed"
    echo "::notice::re-runs of ${command_word} are refused on fork pull requests; comment it again instead"
    finish_and_exit
  fi

  if ! permission_json="$(gh_json "repos/${repo}/collaborators/${comment_author}/permission")"; then
    reason="permission-unreadable"
    echo "::warning::could not check ${comment_author}'s permission in ${repo}"
    finish_and_exit
  fi
  if ! permission="$(printf '%s' "$permission_json" | jq -er '.permission | select(type == "string")' 2>/dev/null)"; then
    reason="permission-unreadable"
    echo "::warning::the permission response for ${comment_author} was unreadable"
    finish_and_exit
  fi
  if ! has_write_permission "$permission"; then
    reason="insufficient-permission"
    echo "::notice::${comment_author} has ${permission} access; a fork command needs write access"
    finish_and_exit
  fi
else
  is_fork=false
fi

should_run=true
option=""
if [[ -n "$repeat" ]]; then
  option="--repeat ${repeat}"
elif (( run_count > 1 )); then
  option="--runs ${run_count}"
fi
if [[ -n "$REQUEST_TIMEOUT" ]]; then
  option="${option:+${option} }--timeout ${REQUEST_TIMEOUT}"
fi
request="$(request_display "$filter" "$focus" "$target")"
base_name="$(check_name "$prefix" "$request" 60)"
# Scoped to the pull request. A caller that dispatches fork runs from the base
# branch has no other per-PR value in its concurrency group, so without this two
# fork PRs sending the same filter would cancel each other.
base_key="pr-$(sanitize_slug "$pr_number" 20)-$(concurrency_key "$(request_identity "$filter" "$focus" "$target")")"
request="$(request_display "$filter" "$focus" "$target" "$option")"

# --- 4. Open the check-run ---------------------------------------------------
# On the resolved head SHA, never on github.sha: for issue_comment that is the
# default branch, so a check created there is invisible on the pull request.
#
# The run link goes in the summary, not only in details_url. GitHub overrides
# details_url for check-runs owned by the github-actions app, so "View details"
# lands on the check-run's own page and never reaches the logs. Verified in the
# integration repo: details_url came back equal to html_url on every check-run,
# on create and on update alike. The summary is stored verbatim, so it is the
# only link that survives. details_url stays because a real GitHub App would
# have it honoured, and because it costs nothing.
summary="Requested by @${comment_author} with \`${command_word} ${request}\`."
if [[ -n "$run_id" ]]; then
  summary="${summary}"$'\n\n'"[View the run](${server_url}/${repo}/actions/runs/${run_id})"
fi

# The app opens the check only when the workflow that will finish it can close
# it too: GitHub lets only the identity that opened a check-run complete it.
# TODO(DEVOPS-1629): drop this check once no caller can dispatch a finish without the app key.
check_token="${GH_TOKEN:-}"
if [[ -n "${INPUT_APP_TOKEN:-}" ]]; then
  finish_workflow="${INPUT_FINISH_WORKFLOW:-e2e-ginkgo.yaml}"
  dispatch_ref="$(dispatch_ref_for "$is_fork" "$head_ref" "$base_ref")"
  workflow_yaml=""
  if workflow_json="$(gh_json --method GET "repos/${repo}/contents/.github/workflows/${finish_workflow}" -f "ref=${dispatch_ref}")"; then
    workflow_yaml="$(printf '%s' "$workflow_json" | jq -r '.content // ""' 2>/dev/null | base64 -d 2>/dev/null)" || workflow_yaml=""
  fi
  if finishes_with_app "$workflow_yaml"; then
    check_token="$INPUT_APP_TOKEN"
    echo "::notice::opening the check with the GitHub App; ${finish_workflow} on ${dispatch_ref} finishes with it"
  else
    echo "::notice::opening the check with github-token; ${finish_workflow} on ${dispatch_ref} does not finish with the GitHub App"
  fi
fi

# --- 4a. The reply ------------------------------------------------------------
# Posted before the checks, so each check can carry the reply's id and every
# later step finds the reply from the check alone. A re-run of this workflow
# reuses the reply; its checks carry the new attempt, which replaces the rows.
reply_id=""
reply_created=false
if [[ "$want_reply" == "true" && "$comment_id" =~ ^[0-9]+$ ]]; then
  gh api --method POST "repos/${repo}/issues/comments/${comment_id}/reactions" -f "content=eyes" \
    >/dev/null 2>&1 || echo "::warning::could not react to comment ${comment_id}"
  if reply_id="$(reply_find "$repo" "$pr_number" "$comment_id")"; then
    if [[ -z "$reply_id" ]]; then
      new_state="$(jq -c -n --argjson c "$comment_id" --arg cmd "${command_word} ${args}" --arg sha "$head_sha" \
        '{v: 2, comment_id: $c, command: $cmd, sha: $sha}')"
      if reply_id="$(reply_create "$repo" "$pr_number" "$new_state")" && [[ -n "$reply_id" ]]; then
        reply_created=true
      else
        reply_id=""
        echo "::warning::could not post the reply to comment ${comment_id}"
      fi
    fi
  else
    reply_id=""
    echo "::warning::could not list the comments of ${repo}#${pr_number}; not replying"
  fi
fi

# open_check <name> <label> — creates one check-run and prints its id; fails on anything
# that would leave a check nothing can close.
open_check() {
  local created id
  local -a extra=()
  if [[ -n "$reply_id" ]]; then
    extra=(-f "external_id=$(jq -c -n --argjson r "$reply_id" --argjson a "$run_attempt" --arg l "$2" \
      '{r: $r, a: $a, l: $l}')")
  fi
  if ! created="$(GH_TOKEN="$check_token" gh_json --method POST "repos/${repo}/check-runs" \
    -f "name=${1}" \
    -f "head_sha=${head_sha}" \
    -f "status=in_progress" \
    -f "details_url=${server_url}/${repo}/actions/runs/${run_id}" \
    -f "output[title]=Running" \
    -f "output[summary]=${summary}" \
    ${extra[@]+"${extra[@]}"})"; then
    echo "::warning::could not create the check-run ${1}; not starting a run" >&2
    return 1
  fi
  if ! id="$(printf '%s' "$created" | jq -r '
    if type == "object" and ((.id // null) | type) == "number"
    then .id
    else ""
    end
  ' 2>/dev/null)" || [[ -z "$id" ]]; then
    echo "::warning::the check-run create for ${1} returned no readable id; not starting a run" >&2
    return 1
  fi
  printf '%s' "$id"
}

# One check per run, each with its own key, so the runs neither cancel nor hide
# each other, and a repeated command replaces them one for one.
opened=()
label_base="${run_label:-$prefix}"
# reply_update — draws this invocation's checks into the reply, or removes a
# reply this invocation posted when none of its checks opened.
reply_update() {
  [[ -n "$reply_id" ]] || return 0
  if [[ ${#opened[@]} -eq 0 && "$reply_created" == "true" ]]; then
    gh api --method DELETE "repos/${repo}/issues/comments/${reply_id}" >/dev/null 2>&1 ||
      echo "::warning::could not remove the empty reply ${reply_id}"
    return 0
  fi
  reply_refresh "$repo" "$reply_id" "$head_sha"
}
for (( k = 1; k <= run_count; k++ )); do
  run_name="$base_name"
  run_key="$base_key"
  if [[ -n "$repeat" ]]; then
    run_name="${base_name} (repeat ${repeat})"
    run_key="${base_key}-repeat-${repeat}"
  elif (( run_count > 1 )); then
    run_name="${base_name} (run ${k}/${run_count})"
    run_key="${base_key}-run-${k}-of-${run_count}"
  fi

  if ! opened_id="$(open_check "$run_name" "$(run_label "$label_base" "$repeat" "$k" "$run_count")")"; then
    # No run starts, so close what this command opened rather than leave it spinning.
    for id in ${opened[@]+"${opened[@]}"}; do
      GH_TOKEN="$check_token" gh_json --method PATCH "repos/${repo}/check-runs/${id}" \
        -f "status=completed" \
        -f "conclusion=failure" \
        -f "output[title]=Not started" \
        -f "output[summary]=Another run of this command could not be opened, so none started. Comment the command again." \
        >/dev/null || echo "::warning::could not close check-run ${id}"
    done
    reply_update
    reason="check-run-not-created"
    should_run=false
    runs_json="[]"
    finish_and_exit
  fi
  opened+=("$opened_id")
  runs_json="$(jq -c --argjson id "$opened_id" --arg key "$run_key" --arg name "$run_name" \
    '. + [{"check-run-id": $id, "concurrency-key": $key, "check-name": $name}]' <<< "$runs_json")"
  echo "::notice::started ${run_name} on ${head_sha}"
done

reply_update

# The single-run outputs keep naming the first run for callers that read only those.
check_run_id="$(jq -r '.[0]["check-run-id"]' <<< "$runs_json")"
concurrency_key="$(jq -r '.[0]["concurrency-key"]' <<< "$runs_json")"
name="$(jq -r '.[0]["check-name"]' <<< "$runs_json")"
finish_and_exit
