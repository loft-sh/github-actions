#!/usr/bin/env python3
"""Rerun one group's failed specs on fresh clusters before the agent decides anything.
Dispatches e2e-ginkgo.yaml at the nightly's commit, finds the runs by a marker in their title, waits, and reads their reports."""

import argparse
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone

from collect_nightly import DOWNLOAD_ERRORS, FAIL_STATES, download_report, parse_report, retried, setting

WORKFLOW = "e2e-ginkgo.yaml"
OPTIONAL_INPUTS = "ginkgo-repeat,use-license-server,arch,compose-with-pr,run-label"  # what loft-enterprise's e2e workflow takes beyond the inputs every repository's has
NO_RUN_LABEL = "the e2e workflow has no run-label input, so its dispatched runs could not be found by their title: add run-label and a run-name to it"


def e2e_workflow():
    """The e2e workflow file the reruns and the verification dispatch."""
    return setting("E2E_WORKFLOW", WORKFLOW)


def lane_labels():
    """Labels of specs that only the nightly can host, comma-separated in `FLAKE_AUTOPILOT_RERUN_SKIP_LABELS`: in vcluster-pro
    `nodetype:real-nodes`, whose BeforeAll skips without the EC2 hosts only the nightly provisions. A rerun of such a
    spec through the e2e workflow selects it, skips it and runs nothing, so it is not dispatched."""
    return {s.strip() for s in setting("RERUN_SKIP_LABELS", "").split(",") if s.strip()}


def lane_label(specs):
    """The first lane-only label a spec of the group carries, "" when none does."""
    wanted = lane_labels()
    return next((lab for s in specs for lab in sorted(s.get("labels") or []) if lab in wanted), "")


def partition_lane_specs(specs, labels):
    """Return safe targets and exclusions without splitting an ordered container."""
    excluded = []
    candidates = []
    for spec in specs:
        matched = sorted(set(spec.get("labels") or []) & labels)
        if matched:
            excluded.append({"name": spec["full_name"], "label": matched[0]})
        else:
            candidates.append(spec)
    blocked = {(spec.get("suite") or "", spec["full_name"])
               for spec in specs if set(spec.get("labels") or []) & labels}
    safe = []
    for spec in candidates:
        names = spec.get("container_specs") or [spec["full_name"]]
        candidate_suite = spec.get("suite") or ""
        overlap = sorted(name for suite, name in blocked
                         if (not suite or not candidate_suite or suite == candidate_suite) and name in names)
        if overlap:
            excluded.append({"name": spec["full_name"], "label": "",
                             "blocked_by": overlap})
        else:
            safe.append(spec)
    return safe, excluded


def exclusions_reason(excluded):
    parts = []
    for item in excluded:
        if item["label"]:
            parts.append(f"a spec carries `{item['label']}`: `{item['name']}`, so {e2e_workflow()} would skip it")
        else:
            names = ", ".join(f"`{name}`" for name in item["blocked_by"])
            parts.append(f"`{item['name']}` shares an ordered container with {names}")
    return "not rerun: " + "; ".join(parts) + "; the rerun workflow cannot host the lane"


def optional_inputs():
    """The dispatch inputs the repository's e2e workflow has beyond label, focus, head sha and concurrency key. `run-label`
    names a run in its title, the one way to find it since a dispatch returns no run id: a workflow without it is not dispatched."""
    return {s.strip() for s in setting("E2E_OPTIONAL_INPUTS", OPTIONAL_INPUTS).split(",") if s.strip()}
FIND_MINUTES = 5
POLL_SECONDS = 60
REPEAT_WAIT_MINUTES = 30
ARCHES = ("arm64", "amd64")


READ_COMMANDS = {("pr", "diff"), ("pr", "view"), ("pr", "checks"), ("run", "view"), ("run", "list"), ("run", "download")}
WRITE_FLAGS = ("-X", "--method", "-f", "--raw-field", "-F", "--field", "--input")


def reads(args):
    """True for a `gh` call that only reads, a plain `gh api` GET or a view, diff, list or download: repeating one of
    these after a brief error repeats nothing, where a repeated comment, label or dispatch could go through twice."""
    if tuple(args[:1]) == ("api",):
        return not any(a in WRITE_FLAGS or a.startswith(("-X", "--method=")) for a in args)
    return tuple(args[:2]) in READ_COMMANDS


def gh(*args):
    def run():
        out = subprocess.run(["gh", *args], capture_output=True, text=True)
        if out.returncode != 0:
            raise subprocess.CalledProcessError(out.returncode, ["gh", *args], out.stdout, out.stderr)
        return out
    try:
        return (retried(run) if reads(args) else run()).stdout
    except subprocess.CalledProcessError as e:
        raise RuntimeError(f"gh {' '.join(args[:3])} failed: {(e.stderr or '').strip()[:500]}") from None


def gh_api(path):
    return json.loads(gh("api", path))


def slug(label):
    return re.sub(r"[^a-z0-9]+", "-", label.lower()).strip("-")


def focus_regex(specs):
    """Exactly the specs of each failed spec's innermost container, by full name, so the Ordered specs before
    it run and set up its state and a sibling container with the same first words stays out.
    Ginkgo matches the focus against "<suite description> <spec text>" (internal/focus.go), so the suite
    description is the start anchor; without it the regex only anchors on the space before the spec text."""
    by_suite = {}
    for s in specs:
        by_suite.setdefault(s.get("suite") or "", set()).update(s.get("container_specs") or [s["full_name"]])
    return "|".join(
        ("^" + re.escape(suite) if suite else "") + r"\ (?:" + "|".join(re.escape(n) for n in sorted(names)) + ")$"
        for suite, names in sorted(by_suite.items()))


def arch_of(jobs):
    """The architecture the run's Ginkgo job ran on, from its runner labels; "" when the labels do not say."""
    for job in jobs or []:
        if "ginkgo" not in (job.get("name") or "").lower():
            continue
        for label in job.get("labels") or []:
            for arch in ARCHES:
                if arch in label:
                    return arch
        if any(label.startswith("large-") for label in job.get("labels") or []):
            return "amd64"
    return ""


def dispatch(repo, ref, group, head_sha, marker, focus=None, arch="", platform_image=""):
    """One run of the group's label filter at `head_sha`; the focus defaults to the group's specs, "" runs the whole
    feature. A group with `repeat` runs its specs that many extra times within the run. `arch` pins the runner to
    the one the nightly used, and `platform_image` the Platform build, where the e2e workflow takes them; without
    them it picks its defaults."""
    extra = optional_inputs()
    if "run-label" not in extra:
        raise RuntimeError(NO_RUN_LABEL)
    gh("workflow", "run", e2e_workflow(), "--repo", repo, "--ref", ref,
       "-f", f"ginkgo-label={group['filter']}",
       "-f", f"ginkgo-focus={focus_regex(group['specs']) if focus is None else focus}",
       *(["-f", f"ginkgo-repeat={int(group.get('repeat') or 0)}"] if "ginkgo-repeat" in extra else []),
       "-f", f"head-sha={head_sha}",
       *(["-f", "compose-with-pr=false"] if "compose-with-pr" in extra else []),
       *(["-f", "use-license-server=true"] if "use-license-server" in extra else []),
       "-f", f"concurrency-key={marker}",
       "-f", f"run-label={marker}",
       *(["-f", f"arch={arch}"] if arch and "arch" in extra else []),
       *(["-f", f"platform-image={platform_image}"] if platform_image and "platform-image" in extra else []))


def dispatched_runs(repo, since_iso):
    """This workflow's dispatched runs created since the dispatch, newest first: one call serves every rerun of the group."""
    data = gh_api(f"repos/{repo}/actions/workflows/{e2e_workflow()}/runs"
                  f"?event=workflow_dispatch&created=>={since_iso}&per_page=100")
    return data.get("workflow_runs", [])


def find_runs(repo, markers, since_iso, deadline):
    """Run id per rerun number, found by the marker in the run title; a run that never shows maps to None."""
    found = {}
    while True:
        for run in dispatched_runs(repo, since_iso):
            title = (run.get("display_title") or "") + " "
            for n, marker in markers.items():
                if n not in found and f"rerun {marker} " in title:
                    found[n] = run["id"]
        if len(found) == len(markers) or time.time() >= deadline:
            return {n: found.get(n) for n in markers}
        time.sleep(POLL_SECONDS)


def wait_runs(repo, run_ids, since_iso, deadline):
    """Final run per rerun number; a run still going at the deadline is reported as `timeout`."""
    results = {}
    pending = dict(run_ids)
    while pending and time.time() < deadline:
        listed = {r["id"]: r for r in dispatched_runs(repo, since_iso)}
        for n, run_id in list(pending.items()):
            run = listed.get(run_id) or gh_api(f"repos/{repo}/actions/runs/{run_id}")
            if run.get("status") == "completed":
                results[n] = run
                del pending[n]
        if pending:
            time.sleep(POLL_SECONDS)
    for n, run_id in pending.items():
        results[n] = {"id": run_id, "status": "timeout", "conclusion": None,
                      "html_url": f"https://github.com/{repo}/actions/runs/{run_id}"}
        try:  # the result is `timeout` either way; cancelling frees the runner
            gh("run", "cancel", str(run_id), "--repo", repo)
        except RuntimeError as e:
            print(f"::warning::rerun {run_id} outlived the wait and could not be cancelled: {e}", file=sys.stderr)
    return results


def states_for(repo, run, specs):
    """State of each of the group's specs in that run's report (or `no-report`), the other specs of their containers
    that failed (an Ordered predecessor failing skips the target), and the message of each spec that skipped itself,
    such as a BeforeAll that finds the run lacks what the spec needs."""
    if run.get("status") != "completed":
        return {s["full_name"]: "not-run" for s in specs}, [], {}
    try:
        report = download_report(repo, run["id"])
    except DOWNLOAD_ERRORS as e:  # this run reads as no-report; the other runs keep their result
        print(f"::warning::report of rerun {run['id']} could not be downloaded: {e}", file=sys.stderr)
        report = None
    if not report:
        return {s["full_name"]: "no-report" for s in specs}, [], {}
    parsed = parse_report(report)["specs"]
    states = {s["full_name"]: parsed.get(s["full_name"], {}).get("state", "absent") for s in specs}
    skips = {name: parsed[name]["failure_message"].strip() for name, st in states.items()
             if st == "skipped" and (parsed[name].get("failure_message") or "").strip()}
    containers = {" ".join(s.get("containers") or []) for s in specs} - {""}
    others = sorted(name for name, sp in parsed.items() if sp["state"] in FAIL_STATES and name not in states
                    and any(name.startswith(c + " ") for c in containers))
    return states, others, skips


def hint(summary):
    """`intermittent` when every rerun passed, `consistent` when every one failed, else `mixed`;
    `unavailable` when no rerun produced a state."""
    states = [st for per_spec in summary.values() for st in per_spec]
    ran = [st for st in states if st == "passed" or st in FAIL_STATES]
    if not ran:
        return "unavailable"
    if all(st == "passed" for st in ran):
        return "intermittent"
    if all(st in FAIL_STATES for st in ran):
        return "consistent"
    return "mixed"


def wait_for(group, base_minutes):
    """The wait for a group's runs: the base, plus time for each extra pass a repeated run makes."""
    return base_minutes + REPEAT_WAIT_MINUTES * int(group.get("repeat") or 0)


def rerun(repo, ref, group, head_sha, marker_id, runs, wait_minutes, now=None, arch="", platform_image=""):
    """`marker_id` names the runs in their titles and concurrency keys: the nightly's run id, or the ticket's id."""
    now = now or time.time
    marker_base = f"flake-autopilot-{marker_id}-{slug(group['label'])}"
    since = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    markers = {n: f"{marker_base}-r{n}" for n in range(1, runs + 1)}
    for marker in markers.values():
        dispatch(repo, ref, group, head_sha, marker, arch=arch, platform_image=platform_image)
    run_ids = find_runs(repo, markers, since, now() + FIND_MINUTES * 60)
    found = {n: rid for n, rid in run_ids.items() if rid}
    results = wait_runs(repo, found, since, now() + wait_minutes * 60)
    out_runs = []
    summary = {s["full_name"]: [] for s in group["specs"]}
    for n in markers:
        run = results.get(n)
        if run is None:
            out_runs.append({"n": n, "id": None, "url": "", "status": "not-found", "conclusion": None,
                             "specs": {s["full_name"]: "not-run" for s in group["specs"]}, "other_failures": []})
            continue
        states, others, skips = states_for(repo, run, group["specs"])
        out_runs.append({"n": n, "id": run["id"], "url": run.get("html_url", ""),
                         "status": run.get("status"), "conclusion": run.get("conclusion"), "specs": states,
                         "other_failures": others, **({"skip_reasons": skips} if skips else {})})
        for name, st in states.items():
            summary[name].append(st)
    result = {"group": group["label"], "filter": group["filter"], "head_sha": head_sha, "arch": arch,
              "focus": focus_regex(group["specs"]), "runs": out_runs, "summary": summary, "hint": hint(summary)}
    skipped_after = sorted({o for r in out_runs for o in r["other_failures"] if "skipped" in r["specs"].values()})
    if skipped_after:
        result["note"] = "the target was skipped after another spec of its container failed: " + ", ".join(skipped_after)
    read = [st for per_spec in summary.values() for st in per_spec if st not in ("not-run", "no-report")]
    reasons = sorted({m for r in out_runs for m in (r.get("skip_reasons") or {}).values()})
    if read and all(st == "skipped" for st in read) and reasons and not skipped_after:
        result["note"] = ("the focus selected the specs and they skipped themselves at run time, so the reruns say nothing "
                          "about the failure: " + "; ".join(reasons)[:500])
    if read and all(st == "absent" for st in read):
        result["note"] = "the focus matched no spec of the group in the rerun reports; check the focus against the suite text"
    return result


def write_summary(path, result):
    lines = ["", f"### Reruns for `{result['group']}` at `{result['head_sha'][:12]}`" + (f" on {result['arch']}" if result.get("arch") else ""),
             f"- Signal: **{result['hint']}**" + (f", {result['reason']}" if result.get("reason") else "")]
    if result.get("note"):
        lines.append(f"- Note: {result['note']}")
    for run in result["runs"]:
        link = f"[{run['id']}]({run['url']})" if run["id"] else "not found"
        states = ", ".join(f"{name.split(' ')[-1]}: {st}" for name, st in run["specs"].items())
        others = f", other failures in the container: {len(run['other_failures'])}" if run.get("other_failures") else ""
        lines.append(f"- Run {run['n']}: {link}, {run['status']}/{run['conclusion']}: {states}{others}")
    with open(path, "a") as f:
        f.write("\n".join(lines) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", default="loft-sh/loft-enterprise")
    ap.add_argument("--ref", default="main")
    ap.add_argument("--group-json", required=True)
    ap.add_argument("--nightly", required=True, help="nightly.json for the commit and run id")
    ap.add_argument("--runs", type=int, default=2, help="used when the group carries no rerun plan")
    ap.add_argument("--wait-min", type=int, default=90, help="observed focused reruns: 9 to 60 minutes")
    ap.add_argument("--out", required=True)
    ap.add_argument("--summary")
    args = ap.parse_args()
    group = json.loads(args.group_json)
    with open(args.nightly) as f:
        nightly = json.load(f)
    latest = nightly["latest_run"]
    runs = group.get("reruns", args.runs)
    safe, excluded = partition_lane_specs(group["specs"], lane_labels()) if runs else (group["specs"], [])
    if runs == 0:
        result = {"group": group["label"], "filter": group["filter"], "head_sha": latest["head_sha"],
                  "runs": [], "summary": {}, "hint": "not-needed",
                  "reason": group.get("rerun_reason", "history already decides")}
    elif excluded and not safe:
        result = {"group": group["label"], "filter": group["filter"], "head_sha": latest["head_sha"],
                  "runs": [], "summary": {}, "hint": "unavailable",
                  "reason": exclusions_reason(excluded), "reason_code": "lane_excluded", "lane_exclusions": excluded}
    else:
        try:
            safe_group = {**group, "specs": safe}
            result = rerun(args.repo, args.ref, safe_group, latest["head_sha"], nightly.get("rerun_marker") or latest["run_id"], runs, wait_for(group, args.wait_min), arch=arch_of(latest.get("jobs")), platform_image=latest.get("platform_image") or "")
            result["reason"] = group.get("rerun_reason", "")
        except Exception as e:  # noqa: BLE001 - a failed rerun must not stop the agent
            print(f"::warning::reruns for {group['label']} failed: {e}", file=sys.stderr)
            result = {"group": group["label"], "filter": group["filter"], "head_sha": latest["head_sha"],
                      "runs": [], "summary": {}, "hint": "unavailable", "reason": f"rerun failed: {str(e)[:300]}"}
        if excluded:
            result["lane_exclusions"] = excluded
            result["reason"] = "; ".join(filter(None, [result["reason"], exclusions_reason(excluded)]))
            result["hint"] = "unavailable"  # Eligible results cannot decide the whole group.
    with open(args.out, "w") as f:
        json.dump(result, f, indent=2)
    if args.summary:
        write_summary(args.summary, result)
    print(f"wrote {args.out}: {result['hint']}", file=sys.stderr)


if __name__ == "__main__":
    main()
