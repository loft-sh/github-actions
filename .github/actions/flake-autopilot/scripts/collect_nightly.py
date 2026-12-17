#!/usr/bin/env python3
"""Collect one nightly run plus its history and classify every failed spec as broken, flaky or new.
Copied from the nightly-e2e-report skill in loft-sh/ai-skills, with --run-id, --latest-report and labels added."""

import argparse
import io
import json
import os
import re
import subprocess
import time
import sys
import uuid
import zipfile
from datetime import datetime

FAIL_STATES = {"failed", "panicked", "timedout", "interrupted", "aborted"}
MAX_SPEC_ENTRY_CHARS = 60000  # a spec's report entries in all, the most the agent ever receives for one spec
MAX_FAILED_WITH_ENTRIES = 8  # past the autopilot's spec cap the run stops, so the entries would only weigh down nightly.json
BROKEN_STREAK = 3
MIN_HISTORY = 3  # fewer runs with a pass or a failure is `new`, for classify and the rerun plan alike
REPORT_ARTIFACT = "ginkgo-report"


def setting(name, default):
    """A repository setting of the autopilot: `FLAKE_AUTOPILOT_<NAME>` in the workflow's environment, else the default
    loft-enterprise runs with. A setting that is present but empty is empty."""
    value = os.environ.get(f"FLAKE_AUTOPILOT_{name}")
    return default if value is None else value


def report_artifact():
    return setting("REPORT_ARTIFACT", REPORT_ARTIFACT)


def test_roots():
    """The directories a flake fix may change, comma-separated in `FLAKE_AUTOPILOT_TEST_ROOTS`, each ending in a slash:
    `e2e/` alone in loft-enterprise, `e2e/` and the staged OSS tests in vcluster-pro."""
    roots = [r.strip() for r in setting("TEST_ROOTS", "e2e/").split(",") if r.strip()]
    return tuple(r if r.endswith("/") else r + "/" for r in roots) or ("e2e/",)


def path_map():
    """Path prefixes a report prints differently from the tree, `from=to` pairs comma-separated in
    `FLAKE_AUTOPILOT_PATH_MAP`. vcluster-pro reports its staged OSS specs under `vendor/.../vcluster/`, a symlink the
    GitHub API cannot read, while the files live under `staging/.../vcluster/`."""
    pairs = [p.split("=", 1) for p in setting("PATH_MAP", "").split(",") if "=" in p]
    return [(a.strip(), b.strip()) for a, b in pairs if a.strip()]


def repo_name(repo=None):
    """The name of `owner/name`, the repository the workflow runs in when none is given."""
    return (repo or os.environ.get("GITHUB_REPOSITORY") or "loft-sh/loft-enterprise").rsplit("/", 1)[-1]


def runner_path_marker(repo=None):
    """What precedes the repository's files in a runner path: `/<name>/<name>/` under the runner's work directory."""
    name = repo_name(repo)
    return f"/{name}/{name}/"


RUNNER_PATH_MARKER = runner_path_marker()
# Secret-shaped strings a failing spec may print; GitHub masks registered secrets only.
REDACTED = "[redacted]"
NEIGHBOUR_CAP = 10
KUBECONFIG_KEYS = r"(?:client-key-data|client-certificate-data|certificate-authority-data)"
# The keys whose values are credentials; the inline, flag and YAML-block patterns below all build on this one list.
SECRET_KEYS = r"(?:password|passwd|passphrase|secret|token|api[_-]?key|access[_-]?key|certificate[_-]?key|private[_-]?key|dockerconfigjson)"
SECRET_PATTERNS = [
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)", re.S), REDACTED),
    # kubeconfig data as a YAML block (the value on the following indented lines), then plain or JSON-quoted
    (re.compile(r"(" + KUBECONFIG_KEYS + r"[\"']?\s*:\s*\|[-+]?[^\n]*)((?:\n[ \t]+[A-Za-z0-9+/=]+(?=\n|$))+)"), r"\g<1>\n    " + REDACTED),
    (re.compile(r"(" + KUBECONFIG_KEYS + r"[\"']?\s*:\s*[\"']?)(?!\|)[^\s\"']+"), r"\g<1>" + REDACTED),
    (re.compile(r"(?i)\b(?:bearer|basic)\s+(?=[A-Za-z0-9._~+/=-]*[0-9+/=])[A-Za-z0-9._~+/=-]{8,}"), REDACTED),
    (re.compile(r"(\b[A-Za-z0-9_.-]+:)[^@\s/]+(?=@(?:tcp|unix)\()"), r"\g<1>" + REDACTED),  # Go SQL DSN, user:password@tcp(host)/db
    (re.compile(r"(?i)(--certificate-key[\s=]+)[0-9a-f]{64}\b"), r"\g<1>" + REDACTED),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"), REDACTED),
    (re.compile(r"\b(?:sk-ant-[A-Za-z0-9_-]{8,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}|AKIA[0-9A-Z]{16})\b"), REDACTED),
    (re.compile(r"\b[a-z0-9]{6}\.[a-z0-9]{16}\b"), REDACTED),  # kubeadm bootstrap token
    # base64 of `-----BEGIN`, `apiVersion:`, `{"apiVersion"` and `{"auths":`: a key, a kubeconfig or a docker config as a Secret prints it
    (re.compile(r"\b(?:LS0tLS1CRUdJTi|YXBpVmVyc2lvbj|eyJhcGlWZXJzaW9u|eyJhdXRocyI6)[A-Za-z0-9+/=]{20,}(?:\n[ \t]*[A-Za-z0-9+/=]{20,}(?=\n|$))*"), REDACTED),
    # a password value in quotes, which may hold spaces or commas, or as a YAML block on the deeper lines below its key
    (re.compile(r"(?i)((?:[a-z_-]*(?:password|passwd|passphrase)[0-9]*[\"']?\s*[=:]\s*|--[a-z-]*(?:password|passwd|passphrase)[a-z0-9-]*[ \t=]+)([\"']))(?:(?!\2)[^\n\\]|\\.|\2\2)+\2"), r"\g<1>" + REDACTED + r"\g<2>"),
    (re.compile(r"(?im)^([ \t]*)([\"']?[a-z_.-]*" + SECRET_KEYS + r"[a-z0-9_-]*[\"']?\s*:\s*[|>][-+]?)[ \t]*((?:\n(?:[ \t]*$|\1[ \t]+[^\n]*))+)"), r"\g<1>\g<2>\n\g<1>    " + REDACTED),
]
# `password=...`, `"token": "..."`, `--access-key ...` and the like. A password has no shape, so every value under a
# key that ends in password or passphrase is replaced; under the other keys only a value that looks like a credential
# is, and a plain lowercase name or path (`imagePullSecret: regcred`, `secret: default/my-tls`, `tokenReview: denied`)
# stays, so the agent still sees the resource the failure points at.
SECRET_ASSIGNMENT = re.compile(r"(?i)(([a-z_-]*" + SECRET_KEYS + r"[a-z0-9_-]*)[\"']?\s*[=:]\s*[\"']?)(?![|>][-+]?(?:\s|$))([^\s\"',]+)")
SECRET_FLAG = re.compile(r"(?i)(--[a-z-]*" + SECRET_KEYS + r"[a-z0-9-]*)([ \t]+[\"']?)([^\s\"',-][^\s\"',]*)")  # `--password x`
URL_USERINFO = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)([^/\s@]*)@")
PASSWORD_KEY = re.compile(r"(?i)(?:password|passwd|passphrase)[0-9]*$")
PLAIN_NAME = re.compile(r"/?[a-z0-9][a-z0-9._-]*(?:/[a-z0-9._-]+)*")
LONG_OPAQUE = re.compile(r"[a-z0-9]{32,}")  # a hex or alphanumeric token; a resource name of that length has dashes


def credential_like(key, value):
    if PASSWORD_KEY.search(key) is not None:
        return True
    if value.startswith("$"):  # a shell variable, not its value
        return False
    return len(value) >= 8 and (not PLAIN_NAME.fullmatch(value) or LONG_OPAQUE.fullmatch(value) is not None)


TRANSIENT = re.compile(rb"HTTP 5\d\d|timed? ?out|connection reset|unexpected EOF|temporarily unavailable|TLS handshake", re.I)
RETRY_SLEEP = time.sleep


def retried(call, attempts=3):
    """`call()` again after a brief server or network error, twice at most; any other error raises at once."""
    for attempt in range(attempts):
        try:
            return call()
        except subprocess.CalledProcessError as e:
            err = e.stderr if isinstance(e.stderr, bytes) else str(e.stderr or "").encode()
            if attempt == attempts - 1 or not TRANSIENT.search(err):
                raise
            RETRY_SLEEP(2 * (attempt + 1))


def gh_api(path, binary=False):
    """One GitHub API read, through `retried`."""
    # Raw responses may contain ANSI (Ginkgo logs) or arbitrary archive bytes.
    # Capture them for parsing; never render them directly to the terminal.
    cmd = ["gh", "api"] + (["--allow-escape-sequences"] if binary else []) + [path]
    out = retried(lambda: subprocess.run(cmd, check=True, capture_output=True))
    return out.stdout if binary else json.loads(out.stdout)


def parse_time(value):
    """A Ginkgo timestamp as a datetime, or None; Ginkgo writes nanoseconds, Python reads microseconds."""
    if not value:
        return None
    value = re.sub(r"(\.\d{6})\d+", r"\1", value).replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def neighbours_of(name, specs):
    """The specs that could have touched shared state while `name` ran: the ones running at the same time on
    other parallel processes (most overlap first) and the one that ran just before on the same process."""
    me = specs[name]
    start, end = parse_time(me.get("started_at")), parse_time(me.get("ended_at"))
    if not start or not end:
        return []
    concurrent, previous = [], None
    for other, sp in specs.items():
        if other == name:
            continue
        o_start, o_end = parse_time(sp.get("started_at")), parse_time(sp.get("ended_at"))
        if not o_start or not o_end:
            continue
        if sp.get("parallel_process") == me.get("parallel_process"):
            if o_end <= start and (previous is None or o_end > previous[0]):
                previous = (o_end, {"full_name": other, "state": sp["state"], "ran": "just before, same process"})
            continue
        overlap = (min(end, o_end) - max(start, o_start)).total_seconds()
        if overlap > 0:
            concurrent.append({"full_name": other, "state": sp["state"], "ran": "at the same time", "overlap_seconds": round(overlap, 1)})
    found = sorted(concurrent, key=lambda n: -n["overlap_seconds"])[:NEIGHBOUR_CAP]
    return found + ([previous[1]] if previous else [])


def redact(text):
    """Replace secret-shaped strings before the text reaches the agent, an artifact or the job summary."""
    if not text:
        return text
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    text = URL_USERINFO.sub(redact_userinfo, text)
    text = SECRET_FLAG.sub(lambda m: m.group(1) + m.group(2) + (REDACTED if credential_like(m.group(1), m.group(3)) else m.group(3)), text)
    return SECRET_ASSIGNMENT.sub(lambda m: m.group(1) + (REDACTED if credential_like(m.group(2), m.group(3)) else m.group(3)), text)


def redact_userinfo(m):
    """`scheme://user:password@`: the password goes, and so does a user that is a token standing in for one."""
    user, sep, password = m.group(2).partition(":")
    if sep:
        return m.group(1) + user + ":" + (REDACTED if password else "") + "@"
    return m.group(1) + (REDACTED if credential_like("", user) else user) + "@"


def redact_values(obj):
    """`redact` applied to every string inside a parsed JSON value, so the structure stays valid."""
    if isinstance(obj, str):
        return redact(obj)
    if isinstance(obj, list):
        return [redact_values(x) for x in obj]
    if isinstance(obj, dict):
        return {k: redact_values(v) for k, v in obj.items()}
    return obj


def write_output(path, name, value):
    """A GITHUB_OUTPUT value in the heredoc form, so %, newlines and carriage returns survive the runner's decoding."""
    marker = "EOF_" + uuid.uuid4().hex
    with open(path, "a") as f:
        f.write(f"{name}<<{marker}\n{value}\n{marker}\n")


def run_entry(r):
    return {
        "run_id": r["id"],
        "url": r["html_url"],
        "created_at": r["created_at"],
        "head_sha": r["head_sha"],
        "conclusion": r["conclusion"],
        "event": r.get("event"),
    }


def fetch_run(repo, run_id):
    return run_entry(gh_api(f"repos/{repo}/actions/runs/{run_id}"))


def list_runs(repo, workflow, count, before=None):
    """The last `count` scheduled completed runs, newest first; with `before`, only runs created before it."""
    created = f"&created=<{before}" if before else ""
    data = gh_api(
        f"repos/{repo}/actions/workflows/{workflow}/runs"
        f"?event=schedule&status=completed&per_page={count}{created}"
    )
    runs = [run_entry(r) for r in data["workflow_runs"]]
    if before:
        runs = [r for r in runs if r["created_at"] < before]
    return runs[:count]


def run_jobs(repo, run_id):
    data = gh_api(f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100")
    return [
        {"job_id": j["id"], "name": j["name"], "conclusion": j["conclusion"], "url": j["html_url"], "labels": j.get("labels") or []}
        for j in data["jobs"]
    ]


# A lost or damaged artifact is one `no-report` slot, never a lost night.
DOWNLOAD_ERRORS = (subprocess.CalledProcessError, zipfile.BadZipFile, KeyError, ValueError)


PLATFORM_IMAGE_FILE = "platform-image"  # next to report.json when the nightly records the image digest it tested


def report_artifact_blob(repo, run_id):
    """The bytes of the run's report artifact, None without one."""
    arts = gh_api(f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100")["artifacts"]
    match = [a for a in arts if a["name"] == report_artifact() and not a["expired"]]
    return gh_api(f"repos/{repo}/actions/artifacts/{match[0]['id']}/zip", binary=True) if match else None


_PLATFORM_IMAGES = {}  # (repo, run id) -> the sidecar read along with the report, so the nightly is downloaded once


def sidecar(zf, name):
    return zf.read(name).decode("utf-8", "replace").strip() if name in zf.namelist() else ""


def download_report(repo, run_id):
    blob = report_artifact_blob(repo, run_id)
    if blob is None:
        return None
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        _PLATFORM_IMAGES[(repo, run_id)] = sidecar(zf, PLATFORM_IMAGE_FILE)
        return json.loads(zf.read("report.json"))


def download_platform_image(repo, run_id):
    """The Platform image the nightly tested, from the `platform-image` file next to `report.json` in its report
    artifact; "" when the repository's nightly records none. vcluster-pro resolves the mutable `:head` tag to a digest
    up front, so a rerun handed that digest tests the same Platform build, and a regression in head cannot pass it."""
    blob = report_artifact_blob(repo, run_id)
    if blob is None:
        return ""
    with zipfile.ZipFile(io.BytesIO(blob)) as zf:
        return sidecar(zf, PLATFORM_IMAGE_FILE)


def platform_image_beside(report_path):
    """The `platform-image` file next to a report already on disk: the nightly workflow fetches the artifact before the
    collector runs and hands the report in, so nothing downloads it again. "" when there is none."""
    path = os.path.join(os.path.dirname(os.path.abspath(report_path)), PLATFORM_IMAGE_FILE)
    if not os.path.isfile(path):
        return ""
    with open(path, encoding="utf-8", errors="replace") as f:
        return f.read().strip()


def platform_image_of(repo, run_id):
    """The Platform image read along with the run's report, "" when the report was not downloaded here or carried none."""
    return _PLATFORM_IMAGES.get((repo, run_id), "")


def platform_image_read(repo, run_id):
    """Whether the run's report was downloaded here, so its Platform image, even an absent one, is already known."""
    return (repo, run_id) in _PLATFORM_IMAGES


def full_name(spec):
    """Joined like Ginkgo's Spec.Text(): a leading or trailing space in a text stays, the focus must match it."""
    return " ".join([*(spec.get("ContainerHierarchyTexts") or []), spec["LeafNodeText"]])


def spec_labels(spec):
    labels = set()
    for group in spec.get("ContainerHierarchyLabels") or []:
        labels.update(group or [])
    labels.update(spec.get("LeafNodeLabels") or [])
    return sorted(labels)


def trim_path(path):
    """The path as the tree has it: what follows the runner's checkout marker, with a mapped prefix replaced."""
    p = (path or "").split(RUNNER_PATH_MARKER)[-1]
    for reported, real in path_map():
        if p.startswith(reported):
            return real + p[len(reported):]
    return p


SUITE_NOT_RUN = "Suite did not run because prior suites failed"


def parse_report(report, entries=False, warned=None):
    """The report's specs by name; `entries` also keeps each spec's report entries, wanted for the latest run only;
    `warned`, a set the caller keeps across a history, gets one warning per shared spec name (none without it)."""
    specs = {}
    counts = {}
    reasons = []
    not_run = []
    duplicates = set()
    succeeded = True
    for suite in report:
        suite_reasons = [redact(r) for r in suite.get("SpecialSuiteFailureReasons") or []]
        if not suite.get("SpecReports") and suite_reasons and all(r.startswith(SUITE_NOT_RUN) for r in suite_reasons):
            not_run.append(trim_path(suite.get("SuitePath") or "") or suite.get("SuiteDescription") or "unnamed suite")
        else:
            reasons += suite_reasons
        succeeded = succeeded and bool(suite.get("SuiteSucceeded"))
        for sp in suite.get("SpecReports") or []:
            specs_of(sp, specs, counts, suite.get("SuiteDescription") or "", duplicates, entries)
    for name in sorted(duplicates - warned) if warned is not None else ():  # once per name across the history
        warned.add(name)
        print(f"::warning::two specs share the name {name}; the history counts them as one spec, failing when either failed. Give them distinct names.", file=sys.stderr)
    return {
        "duplicates": sorted(duplicates),
        "suite_succeeded": succeeded,
        "special_failure_reasons": reasons,
        "suites_not_run": sorted(not_run),
        "counts": counts,
        "specs": specs,
    }


def shares(lengths, limit, floor=200):
    """How many chars each of `lengths` texts may keep within `limit` in all: a short text stays whole and hands what
    it leaves to the longer ones, so one long log is not cut to an even share while small dumps sit under theirs.
    The floor keeps a share readable, but never past the budget: with more texts than `limit // floor` every share
    is the even split, at least one char, so the shares add up to `limit` at most."""
    if not lengths:
        return []
    floor = max(1, min(floor, limit // len(lengths)))
    out, left = [0] * len(lengths), limit
    for n, i in enumerate(sorted(range(len(lengths)), key=lambda i: lengths[i])):
        out[i] = max(floor, left // (len(lengths) - n))
        left -= min(lengths[i], out[i])
    return out


def tail(text, limit):
    """`text` within `limit`: its tail, where the failure is, behind a marker that says how much went."""
    if len(text) <= limit:
        return text
    return f"[... {len(text) - limit} chars cut, tail kept ...]\n" + text[-limit:]


def report_entries(sp):
    """The diagnostics a spec attached on failure (pod list, describe, logs, Karpenter objects): name and redacted
    text, the tails of the long ones, within MAX_SPEC_ENTRY_CHARS in all."""
    texts = []
    for e in sp.get("ReportEntries") or []:
        value = e.get("Value") or {}
        text = value.get("Representation")
        if not isinstance(text, str):
            raw = value.get("AsJSON")
            try:
                text = json.loads(raw) if isinstance(raw, str) else ""
            except ValueError:
                text = raw or ""
        texts.append((e.get("Name") or "", redact(text if isinstance(text, str) else json.dumps(text))))  # before any cut
    limits = shares([len(t) for _, t in texts], MAX_SPEC_ENTRY_CHARS)
    return [{"name": name, "text": tail(text, limit)} for (name, text), limit in zip(texts, limits)]


def trim_entries(failures, at_most=MAX_FAILED_WITH_ENTRIES):
    """A nightly with more failed specs than the autopilot handles keeps no entries: the run stops at select anyway."""
    if len(failures) > at_most:
        for f in failures:
            f["report_entries"] = []
    return failures


def specs_of(sp, specs, counts, suite="", duplicates=None, entries=False):
    if sp.get("LeafNodeType") != "It":
        return
    state = sp["State"]
    counts[state] = counts.get(state, 0) + 1
    name = full_name(sp)
    if name in specs:
        if duplicates is not None:
            duplicates.add(name)
        if specs[name]["state"] in FAIL_STATES and state not in FAIL_STATES:
            return
    failure = sp.get("Failure") or {}
    loc = sp.get("LeafNodeLocation") or {}
    floc = failure.get("Location") or {}
    specs[name] = {
        "state": state,
        "leaf": sp["LeafNodeText"],
        "containers": sp.get("ContainerHierarchyTexts") or [],
        "suite": suite,
        "labels": spec_labels(sp),
        "file": trim_path(loc.get("FileName")),
        "line": loc.get("LineNumber"),
        "failure_message": redact(failure.get("Message", "")),
        "failure_node_type": failure.get("FailureNodeType", ""),
        "failure_file": trim_path(floc.get("FileName")),
        "failure_line": floc.get("LineNumber"),
        "parallel_process": sp.get("ParallelProcess"),
        "num_attempts": sp.get("NumAttempts"),
        "started_at": sp.get("StartTime"),
        "ended_at": sp.get("EndTime"),
        "report_entries": report_entries(sp) if entries else [],
    }


def classify(history):
    """history: list of states, newest first. history[0] is the latest run and is a failure.
    Fewer than MIN_HISTORY runs with a pass or a failure is `new`: there is no evidence either way yet."""
    ran = [s for s in history if s in FAIL_STATES or s == "passed"]
    passes = sum(1 for s in ran if s == "passed")
    fails = len(ran) - passes
    streak = 0
    for s in history:
        if s in FAIL_STATES:
            streak += 1
        elif s == "passed":
            break
    if len(ran) < MIN_HISTORY:
        return "new", streak
    if passes == 0:
        return "broken", streak
    if streak >= BROKEN_STREAK:
        return "broken", streak
    if fails - 1 >= 1:
        return "flaky", streak
    return "new", streak


def failure_entry(name, spec, specs, history, window):
    """One failed spec of a run with its verdict from `history` (states newest first, the run's own first)
    and its neighbours among `specs`, the run's parsed specs."""
    category, streak = classify(history)
    pass_idx = next((i for i, s in enumerate(history) if s == "passed"), len(history))
    first_fail = window[max(i for i in range(pass_idx) if history[i] in FAIL_STATES)]
    last_pass = window[pass_idx] if pass_idx < len(history) else None
    return {
        "full_name": name,
        **spec,
        "container_specs": sorted(n for n, sp in specs.items() if sp["containers"] == spec["containers"]),
        "neighbours": neighbours_of(name, specs),
        "history": history,
        "fails_in_window": sum(1 for s in history if s in FAIL_STATES),
        "passes_in_window": sum(1 for s in history if s == "passed"),
        "category": category,
        "streak": streak,
        "first_fail_in_streak": first_fail,
        "last_pass_before_streak": last_pass,
    }


def window_entry(run, found):
    """One slot of the window: the run and whether its report could be read."""
    return {"run_id": run["run_id"], "created_at": run["created_at"], "head_sha": run["head_sha"], "url": run["url"], "report_found": found}


def fetch_reports(repo, runs, latest_report=None):
    """The parsed report of each run, None where there is none or it is damaged. The first run keeps its report
    entries, and `latest_report` stands in for its download."""
    parsed, warned = [], set()
    for i, r in enumerate(runs):
        if i == 0 and latest_report is not None:
            report = latest_report
        else:
            try:
                report = download_report(repo, r["run_id"])
            except DOWNLOAD_ERRORS as e:
                print(f"::warning::report of run {r['run_id']} could not be downloaded: {e}", file=sys.stderr)
                report = None
        parsed.append(parse_report(report, entries=(i == 0), warned=warned) if report else None)
    return parsed


def release_run(repo, ref, branch, default="main"):
    """The release a run tested: its ref, its branch, and when that branch left the default branch ('' when unread)."""
    release = {"ref": ref, "branch": branch, "forked_at": ""}
    try:
        base = gh_api(f"repos/{repo}/compare/{default}...{branch}").get("merge_base_commit") or {}
        release["forked_at"] = ((base.get("commit") or {}).get("committer") or {}).get("date") or ""
    except (subprocess.CalledProcessError, ValueError, AttributeError) as e:
        print(f"::warning::could not read where {branch} left {default}: {e}", file=sys.stderr)
    return release


def build(repo, workflow, count, run_id=None, latest_report=None, release=None, latest_platform_image=""):
    """`release` marks a run a person handed in from a release line: the run is the window's first slot and main's
    scheduled nightlies before it are the rest, so the history says how the spec does on main. `latest_platform_image`
    is the Platform image found beside `latest_report`, which stands in for the download that reads it otherwise."""
    if run_id:
        target = fetch_run(repo, run_id)
        runs = [target, *list_runs(repo, workflow, count - 1, before=target["created_at"])]
    else:
        runs = list_runs(repo, workflow, count)
    if not runs:
        return {"repo": repo, "workflow": workflow, "latest_run": None, "window": [], "failures": []}

    parsed = fetch_reports(repo, runs, latest_report)
    latest = dict(runs[0])
    latest["jobs"] = run_jobs(repo, latest["run_id"])
    latest["report_found"] = parsed[0] is not None
    latest["platform_image"] = latest_platform_image or platform_image_of(repo, latest["run_id"])
    if release:
        latest["release"] = release
    if parsed[0]:
        latest["suite_succeeded"] = parsed[0]["suite_succeeded"]
        latest["special_failure_reasons"] = parsed[0]["special_failure_reasons"]
        latest["suites_not_run"] = parsed[0]["suites_not_run"]
        latest["counts"] = parsed[0]["counts"]

    window = [window_entry(r, p is not None) for r, p in zip(runs, parsed)]

    failures = []
    if parsed[0]:
        for name, spec in parsed[0]["specs"].items():
            if spec["state"] not in FAIL_STATES:
                continue
            history = [
                (p["specs"][name]["state"] if name in p["specs"] else "absent") if p else "no-report"
                for p in parsed
            ]
            failures.append(failure_entry(name, spec, parsed[0]["specs"], history, window))
        trim_entries(failures)
    failures.sort(key=lambda f: ({"broken": 0, "new": 1, "flaky": 2}[f["category"]], f["full_name"]))
    return {"repo": repo, "workflow": workflow, "latest_run": latest, "window": window, "failures": failures}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="loft-sh/loft-enterprise")
    ap.add_argument("--workflow", default=setting("NIGHTLY_WORKFLOW_FILE", "e2e-ginkgo-nightly.yaml"))
    ap.add_argument("--runs", type=int, default=14)
    ap.add_argument("--run-id", help="run to classify; default is the latest scheduled run")
    ap.add_argument("--latest-report", help="path of an already downloaded report.json for that run")
    ap.add_argument("--release-ref", default="", help="the tag or branch of a release run, with --release-branch")
    ap.add_argument("--release-branch", default="", help="the release branch of a release run; empty for a run on main")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    latest_report, latest_platform_image = None, ""
    if args.latest_report:
        with open(args.latest_report) as f:
            latest_report = json.load(f)
        latest_platform_image = platform_image_beside(args.latest_report)
    release = release_run(args.repo, args.release_ref or args.release_branch, args.release_branch) if args.release_branch else None
    data = build(args.repo, args.workflow, args.runs, run_id=args.run_id, latest_report=latest_report, release=release,
                 latest_platform_image=latest_platform_image)
    with open(args.out, "w") as f:
        json.dump(data, f, indent=2)
    print(f"wrote {args.out}: {len(data['failures'])} failing specs", file=sys.stderr)


if __name__ == "__main__":
    main()
