#!/usr/bin/env python3
"""Hold wording that can name a security flaw before the text goes public.

Reads its sources from INPUT_* variables (see action.yml): a pull request
title and body, the commit messages in a range, and a text file. Every line is
matched against the term and allow lists in ../rules.toml. The outputs are
result (pass, match, skipped or error), match-count and skipped.

A match is not a failure. The script reports it and exits 0, so that a later
job can wait for a person to approve the text, unless INPUT_FAIL_ON_MATCH is
true. Only a scan that could not judge its input fails the step.

The rules always come from this action, never from the checkout, so a pull
request cannot weaken the list it is judged against.
"""

import fnmatch
import os
import re
import subprocess
import sys
import tomllib
from dataclasses import dataclass
from pathlib import Path

RULES_PATH = Path(__file__).resolve().parent.parent / "rules.toml"
SCOPES = ("full", "subject")
# A changelog or release-notes entry: a list marker, then an optional
# abbreviated commit sha, before the subject.
ENTRY_PREFIX = re.compile(r"^\s*(?:[-*+]\s+)?(?:[0-9a-f]{7,40}\s+)?")
# Bot-written review summaries are regenerated on every push and are not copied
# into a merge commit; HTML comments hold template instructions.
BODY_NOISE = re.compile(
    r"<!--\s*CURSOR_SUMMARY\s*-->.*?<!--\s*/CURSOR_SUMMARY\s*-->|<!--.*?-->",
    re.DOTALL,
)
REMEDY = (
    "Describe what the code does now, not the flaw it fixes. If this text is "
    "already public, ask an approver of the review environment to approve."
)


class ScanError(Exception):
    """The scan could not judge its input."""


@dataclass(frozen=True)
class Rule:
    id: str
    regex: re.Pattern[str]
    dependency: bool = False


@dataclass(frozen=True)
class Rules:
    terms: tuple[Rule, ...]
    allows: tuple[Rule, ...]
    dependency_subject: re.Pattern[str]


@dataclass(frozen=True)
class Source:
    label: str
    text: str
    # True or False applies to every line; None judges each line on its own,
    # as for a changelog where every line is a separate entry.
    dependency: bool | None


@dataclass(frozen=True)
class Match:
    label: str
    line: int
    term: str
    text: str


def load_rules(path: Path = RULES_PATH) -> Rules:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ScanError(f"cannot read {path.name}: {exc}") from None

    def compile_list(key: str) -> tuple[Rule, ...]:
        rules = []
        for entry in data.get(key, []):
            try:
                rules.append(
                    Rule(
                        entry["id"],
                        re.compile(entry["pattern"], re.IGNORECASE),
                        bool(entry.get("dependency", False)),
                    )
                )
            except (KeyError, TypeError, re.error) as exc:
                raise ScanError(f"{key} entry {entry.get('id', '?')} in {path.name} is invalid: {exc}") from None
        return tuple(rules)

    terms = compile_list("term")
    if not terms:
        raise ScanError(f"{path.name} defines no terms")
    try:
        dependency_subject = re.compile(data["dependency-subject"], re.IGNORECASE)
    except (KeyError, TypeError, re.error) as exc:
        raise ScanError(f"dependency-subject in {path.name} is invalid: {exc}") from None
    return Rules(terms, compile_list("allow"), dependency_subject)


def is_dependency(rules: Rules, subject: str) -> bool:
    return bool(rules.dependency_subject.search(ENTRY_PREFIX.sub("", subject, count=1)))


def find(rules: Rules, source: Source) -> list[Match]:
    """Every term match on every line of source that no allow entry covers.

    One match per term and line: a line that says "leak" twice is one finding.
    """
    matches = []
    for number, line in enumerate(source.text.splitlines(), start=1):
        dependency = source.dependency
        if dependency is None:
            dependency = is_dependency(rules, line)
        cleared = [m.span() for allow in rules.allows for m in allow.regex.finditer(line)]
        for term in rules.terms:
            if dependency and term.dependency:
                continue
            for found in term.regex.finditer(line):
                start, end = found.span()
                if not any(a <= start and end <= b for a, b in cleared):
                    matches.append(Match(source.label, number, term.id, line.strip()))
                    break
    return matches


def subject(message: str) -> str:
    return message.split("\n", 1)[0]


def revision(name: str, value: str) -> str:
    # Refuse anything git could read as an option.
    if not value or value.startswith("-") or any(c.isspace() for c in value):
        raise ScanError(f"{name} is not a revision: {value!r}")
    return value


def commit_messages(start: str, end: str) -> list[tuple[str, str]]:
    """(sha, message) for every non-merge commit in start..end, oldest first."""
    spec = f"{revision('from', start)}..{revision('to', end)}"
    try:
        result = subprocess.run(
            ["git", "log", "--no-merges", "--reverse", "--format=%H%x00%B%x1e", "--end-of-options", spec],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise ScanError(f"cannot run git: {exc}") from None
    if result.returncode != 0:
        raise ScanError(
            f"git log {spec} failed; check out with fetch-depth: 0 so both ends are present. "
            + result.stderr.strip()
        )
    commits = []
    for record in result.stdout.split("\x1e"):
        record = record.strip("\n")
        if record:
            sha, _, message = record.partition("\x00")
            commits.append((sha, message.strip("\n")))
    return commits


def collect(rules: Rules, env: dict[str, str]) -> list[Source]:
    scope = env.get("INPUT_COMMIT_SCOPE") or "full"
    if scope not in SCOPES:
        raise ScanError(f"commit-scope must be one of {', '.join(SCOPES)}, not {scope!r}")

    sources = []
    title = env.get("INPUT_TITLE", "")
    title_is_dependency = is_dependency(rules, title)
    if title:
        sources.append(Source("pull request title", title, title_is_dependency))
    body = env.get("INPUT_BODY", "")
    if body and not title_is_dependency:
        sources.append(Source("pull request body", BODY_NOISE.sub("", body), False))

    start = env.get("INPUT_FROM", "")
    if start:
        for sha, message in commit_messages(start, env.get("INPUT_TO") or "HEAD"):
            first = subject(message)
            text = message if scope == "full" else first
            sources.append(Source(f"commit {sha[:12]}", text, is_dependency(rules, first)))

    path = env.get("INPUT_TEXT_FILE", "")
    if path:
        try:
            content = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ScanError(f"cannot read text-file: {exc}") from None
        sources.append(Source(f"file {Path(path).name}", content, None))

    if not (title or body or start or path):
        raise ScanError("nothing to scan: pass title, body, from, or text-file")
    return sources


def branch_is_skipped(env: dict[str, str], out) -> bool:
    branch = env.get("INPUT_BRANCH", "")
    patterns = [p.strip() for p in env.get("INPUT_SKIP_BRANCHES", "").split(",") if p.strip()]
    if not branch or not any(fnmatch.fnmatchcase(branch, p) for p in patterns):
        return False
    head = env.get("INPUT_HEAD_REPOSITORY", "")
    # A fork chooses its own branch names, so it cannot opt out by naming one.
    if head and head != env.get("GITHUB_REPOSITORY", ""):
        print("::warning::Ignoring skip-branches: this branch lives on a fork.", file=out)
        return False
    if not head:
        print("::warning::Skipped by skip-branches without head-repository; pass it so a fork cannot use the skip list.", file=out)
    return True


def untrusted(text: str) -> str:
    """One log line that the runner cannot parse as a workflow command."""
    printable = "".join(c for c in text if " " <= c <= "~")
    return "| " + printable


def summary_cell(text: str, limit: int = 160) -> str:
    printable = "".join(c for c in text if " " <= c <= "~")
    for c in "`<>|":
        printable = printable.replace(c, "")
    if len(printable) > limit:
        printable = printable[: limit - 3] + "..."
    return printable


def write(path: str | None, lines: list[str]) -> None:
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write("".join(f"{line}\n" for line in lines))


def report(matches: list[Match], env: dict[str, str], out) -> None:
    if not matches:
        print("No security wording found.", file=out)
        write(env.get("GITHUB_STEP_SUMMARY"), ["### Security wording", "", "No security wording found."])
        return
    for match in matches:
        print(f"::warning title=Security wording::{match.label}, line {match.line}: '{match.term}'. {REMEDY}", file=out)
        print(untrusted(match.text), file=out)
    rows = [f"| {m.label} | {m.line} | {m.term} | `{summary_cell(m.text)}` |" for m in matches]
    write(
        env.get("GITHUB_STEP_SUMMARY"),
        [
            "### Security wording held for review",
            "",
            REMEDY,
            "",
            "| Source | Line | Term | Text |",
            "|---|---|---|---|",
            *rows,
        ],
    )


def emit(env: dict[str, str], result: str, count: int, skipped: bool) -> None:
    # Written last, after git has run, so these are the values that survive.
    write(env.get("GITHUB_OUTPUT"), [f"result={result}", f"match-count={count}", f"skipped={str(skipped).lower()}"])


def main(env: dict[str, str] | None = None, out=None, rules_path: Path = RULES_PATH) -> int:
    env = dict(os.environ) if env is None else env
    out = sys.stdout if out is None else out
    fail_on_match = env.get("INPUT_FAIL_ON_MATCH", "false")
    if fail_on_match not in ("true", "false"):
        print(f"::error::fail-on-match must be true or false, not {fail_on_match!r}", file=out)
        emit(env, "error", 0, False)
        return 1
    if branch_is_skipped(env, out):
        print("Branch matches skip-branches; nothing scanned.", file=out)
        emit(env, "skipped", 0, True)
        return 0
    try:
        rules = load_rules(rules_path)
        matches = [m for source in collect(rules, env) for m in find(rules, source)]
    except ScanError as exc:
        print(f"::error::Security wording scan could not run: {exc}", file=out)
        emit(env, "error", 0, False)
        return 1
    report(matches, env, out)
    emit(env, "match" if matches else "pass", len(matches), False)
    return 1 if matches and fail_on_match == "true" else 0


if __name__ == "__main__":
    sys.exit(main())
