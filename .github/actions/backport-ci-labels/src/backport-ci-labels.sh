#!/usr/bin/env bash
# Add one backport-to-* label per active release line to a CI pull request into
# the default branch, so the existing backport workflow opens the release-branch
# PRs when it merges (DEVOPS-2150). README.md describes the rules.
#
# The step never fails the pull request on an expected miss. An unreadable pull
# request, file list or lifecycle source logs a warning with a remedy and exits
# 0 without labelling. Only an invalid caller configuration exits non-zero, so a
# broken caller shows up on the pull request that adds it.
#
# Environment (set by action.yml):
#   GH_TOKEN               token with pull-requests: write and contents: read
#   INPUT_REPOSITORY       owner/repo
#   INPUT_PR_NUMBER        pull request number
#   INPUT_LABEL_PATTERN    backport-to-<branch> pattern with {version}
#   INPUT_LIFECYCLE_URL    docs lifecycle JSON for the repo's product
#   INPUT_PATHS            comma or newline separated path prefixes
#   INPUT_IGNORE_AUTHORS   comma or newline separated logins to skip
#   INPUT_OPT_OUT_LABEL    label that turns the job off for one pull request
#   INPUT_INCLUDE_EOS      true to also label security-only (eos) lines
#   INPUT_DRY_RUN          true to read everything and add no label
#   TODAY                  YYYY-MM-DD override for tests (default: UTC today)
set -uo pipefail

repository="${INPUT_REPOSITORY:-}"
pr_number="${INPUT_PR_NUMBER:-}"
label_pattern="${INPUT_LABEL_PATTERN:-}"
lifecycle_url="${INPUT_LIFECYCLE_URL:-}"
paths_input="${INPUT_PATHS:-}"
ignore_authors_input="${INPUT_IGNORE_AUTHORS:-}"
opt_out_label="${INPUT_OPT_OUT_LABEL:-}"
include_eos="${INPUT_INCLUDE_EOS:-false}"
dry_run="${INPUT_DRY_RUN:-false}"
today="${TODAY:-$(date -u +%F)}"
output_file="${GITHUB_OUTPUT:-/dev/null}"
summary_file="${GITHUB_STEP_SUMMARY:-/dev/null}"

errfile="$(mktemp)"
trap 'rm -f "$errfile"' EXIT

ci_pr=false
labels_json='[]'
added_json='[]'

config_error() {
  echo "::error::$1"
  exit 1
}

# finish <reason>: write the outputs and the job summary, then exit green.
finish() {
  echo "$1"
  {
    echo "ci-pr=$ci_pr"
    echo "labels=$labels_json"
    echo "added=$added_json"
  } >> "$output_file"
  {
    echo "## Backport labels for CI pull requests"
    echo
    # shellcheck disable=SC2016 # the backticks are markdown, not a command
    printf 'Pull request: `%s#%s`\n' "$repository" "$pr_number"
    echo
    echo "$1"
  } >> "$summary_file"
  exit 0
}

# skip_warn <message>: an expected miss. Warn with its remedy and exit green.
skip_warn() {
  echo "::warning::$1"
  finish "$1"
}

last_error() {
  tr '\n' ' ' < "$errfile" | cut -c1-300
}

# split_list <text>: one trimmed item per line from a comma or newline list.
split_list() {
  tr ',' '\n' <<<"$1" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e '/^$/d'
}

to_json_array() {
  if [ "$#" -eq 0 ]; then
    echo '[]'
  else
    printf '%s\n' "$@" | jq -R . | jq -cs .
  fi
}

# --- configuration ---------------------------------------------------------
[[ "$repository" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] ||
  config_error "repository must use owner/repo form, got '$repository'"
[[ "$pr_number" =~ ^[1-9][0-9]*$ ]] ||
  config_error "pr-number must be a positive integer, got '$pr_number'"
[[ "$label_pattern" == backport-to-*'{version}'* ]] ||
  config_error "label-pattern must start with backport-to- and contain {version}, got '$label_pattern'"
[[ "$lifecycle_url" == https://* ]] ||
  config_error "lifecycle-url must be an https URL, got '$lifecycle_url'"
[[ "$include_eos" == true || "$include_eos" == false ]] ||
  config_error "include-eos must be true or false, got '$include_eos'"
[[ "$dry_run" == true || "$dry_run" == false ]] ||
  config_error "dry-run must be true or false, got '$dry_run'"
[[ "$today" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}$ ]] ||
  config_error "TODAY must be YYYY-MM-DD, got '$today'"

mapfile -t path_prefixes < <(split_list "$paths_input")
mapfile -t ignore_authors < <(split_list "$ignore_authors_input")

# --- pull request ----------------------------------------------------------
if ! pr_json="$(gh api "repos/$repository/pulls/$pr_number" 2>"$errfile")" ||
  ! jq -e 'type == "object" and (.base.ref | type) == "string"' >/dev/null 2>&1 <<<"$pr_json"; then
  skip_warn "Could not read $repository#$pr_number ($(last_error)), so no backport label was added. Re-run this job or push a commit to retry."
fi

state="$(jq -r '.state // ""' <<<"$pr_json")"
base_ref="$(jq -r '.base.ref' <<<"$pr_json")"
default_branch="$(jq -r '.base.repo.default_branch // ""' <<<"$pr_json")"
author="$(jq -r '.user.login // ""' <<<"$pr_json")"
title="$(jq -r '.title // ""' <<<"$pr_json")"
mapfile -t existing_labels < <(jq -r '.labels[]?.name | select(type == "string")' <<<"$pr_json")

if [ "$state" != "open" ]; then
  finish "$repository#$pr_number is $state, so it was left alone."
fi
if [ -z "$default_branch" ] || [ "$base_ref" != "$default_branch" ]; then
  finish "$repository#$pr_number targets $base_ref, not the default branch $default_branch. Only pull requests into the default branch get backport labels."
fi
for ignored in "${ignore_authors[@]}"; do
  if [ "${author,,}" = "${ignored,,}" ]; then
    finish "$repository#$pr_number is by $author, which is in ignore-authors. Renovate and Dependabot open their own release-branch pull requests."
  fi
done
if [ -n "$opt_out_label" ]; then
  for label in "${existing_labels[@]}"; do
    if [ "$label" = "$opt_out_label" ]; then
      finish "$repository#$pr_number carries $opt_out_label, so no backport label was added. Remove that label to have them added on the next update."
    fi
  done
fi

# --- is it a CI pull request? ----------------------------------------------
title_re='^(ci[(:!]|fix\(ci\))'
ci_reason=""
if [[ "${title,,}" =~ $title_re ]]; then
  ci_reason="its title starts with a CI type: $title"
elif [ "${#path_prefixes[@]}" -gt 0 ]; then
  if ! files="$(gh api --paginate "repos/$repository/pulls/$pr_number/files?per_page=100" \
    --jq '.[] | .filename, (.previous_filename // empty)' 2>"$errfile")"; then
    skip_warn "Could not list the files of $repository#$pr_number ($(last_error)), so no backport label was added. Re-run this job or push a commit to retry."
  fi
  while IFS= read -r file; do
    [ -n "$file" ] || continue
    for prefix in "${path_prefixes[@]}"; do
      if [[ "$file" == "$prefix"* ]]; then
        ci_reason="it changes $file, under $prefix"
        break 2
      fi
    done
  done <<<"$files"
fi

if [ -z "$ci_reason" ]; then
  finish "$repository#$pr_number is not a CI pull request: its title does not start with ci(, ci: or fix(ci), and no changed file is under $(IFS=,; echo "${path_prefixes[*]}")."
fi
ci_pr=true
echo "$repository#$pr_number is a CI pull request: $ci_reason"

# --- active release lines --------------------------------------------------
if ! lifecycle="$(curl -fsSL --max-time 20 --retry 2 "$lifecycle_url" 2>"$errfile")"; then
  skip_warn "Could not read the release lines from $lifecycle_url ($(last_error)), so no backport label was added. Add the backport-to-* labels by hand, or re-run this job once the docs site answers."
fi

# A version counts as active when the docs say so and its end-of-support date
# has not passed. The docs compute status when the site builds, so the dates
# win over a stale status. Security-only (eos) lines take only the fixes their
# owners pick, so they are labelled only with include-eos.
if ! lines="$(jq -r --arg today "$today" --argjson eos "$include_eos" '
    if (.versions | type) != "array" then error("no versions array") else . end
    | [ .versions[]
        | select(type == "object" and (.version | type) == "string")
        | (if .status == "eol" then "eol"
           elif (.eolDate | type) == "string" and $today >= .eolDate then "eol"
           elif (.eosDate | type) == "string" and $today >= .eosDate then "eos"
           else .status end) as $effective
        | select($effective == "active" or ($eos and $effective == "eos"))
        | .version
        | capture("^(?<major>0|[1-9][0-9]*)\\.(?<minor>0|[1-9][0-9]*)(\\.|$)")
        | [(.major | tonumber), (.minor | tonumber)] ]
    | unique | reverse | .[] | "\(.[0]).\(.[1])"
  ' <<<"$lifecycle" 2>"$errfile")"; then
  skip_warn "The release-line source $lifecycle_url is not in the lifecycle format ($(last_error)), so no backport label was added. Add the labels by hand and tell Engineering Enablement the format changed."
fi
if [ -z "$lines" ]; then
  skip_warn "$lifecycle_url lists no active release line, so no backport label was added. Add the labels by hand if a line still needs this fix."
fi

# --- one label per line whose release branch exists ------------------------
desired=()
while IFS= read -r line; do
  label="${label_pattern//\{version\}/$line}"
  branch="${label#backport-to-}"
  if ! refs="$(gh api "repos/$repository/git/matching-refs/heads/$branch" --jq '.[].ref' 2>"$errfile")"; then
    echo "::warning::Could not check whether $branch exists ($(last_error)). Keeping $label so the fix is not dropped; remove it if the branch is not cut yet."
    desired+=("$label")
  elif grep -qxF "refs/heads/$branch" <<<"$refs"; then
    desired+=("$label")
  else
    echo "Skipping $label: branch $branch is not cut yet. The line is picked up on the next update after it is cut."
  fi
done <<<"$lines"

labels_json="$(to_json_array "${desired[@]}")"
if [ "${#desired[@]}" -eq 0 ]; then
  finish "No active release line has a release branch yet, so no backport label was added."
fi

missing=()
for label in "${desired[@]}"; do
  present=false
  for existing in "${existing_labels[@]}"; do
    if [ "$existing" = "$label" ]; then
      present=true
      break
    fi
  done
  $present || missing+=("$label")
done

if [ "${#missing[@]}" -eq 0 ]; then
  finish "$repository#$pr_number already carries every backport label: $(IFS=,; echo "${desired[*]}")."
fi
if [ "$dry_run" = true ]; then
  finish "Dry run: would add $(IFS=,; echo "${missing[*]}") to $repository#$pr_number because $ci_reason."
fi

args=()
for label in "${missing[@]}"; do
  args+=(-f "labels[]=$label")
done
if ! gh api -X POST "repos/$repository/issues/$pr_number/labels" "${args[@]}" >/dev/null 2>"$errfile"; then
  skip_warn "Could not add $(IFS=,; echo "${missing[*]}") to $repository#$pr_number ($(last_error)). Add them by hand, and check that the job grants pull-requests: write."
fi
added_json="$(to_json_array "${missing[@]}")"
finish "Added $(IFS=,; echo "${missing[*]}") to $repository#$pr_number because $ci_reason. The backport workflow opens the release-branch pull requests when it merges."
