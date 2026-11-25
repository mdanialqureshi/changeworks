"""Day 31: the defense checklist. What a defense says, checked by code
where code can check it.

`notes/defense.md` has Interview Readiness 10's eight headings, in order,
and every file it names in backticks is here. The final report is the
one its single commit holds, byte for byte, and it measured the freeze
record that `factory-rc1` holds. What the defense claims beyond that is
for a person to read: the checklist says nothing about whether it is
true.
"""

import hashlib
import json
import re
from pathlib import Path

from changeworks.core.factory.final import FINAL_JSON, FREEZE
from changeworks.core.harness.repo import git

DEFENSE = Path("notes") / "defense.md"
HEADINGS = (
    "Problem and user",
    "Baseline",
    "Architecture",
    "Evals and results",
    "One failure and the fix",
    "Safety boundary",
    "Cost and latency",
    "Limits and next step",
)
RC = "factory-rc1"
ELSEWHERE = ("not in this folder: write it, or run the command from the "
             "project folder")  # fmt: skip
# A path in backticks: a file of the project, as a defense names it.
# product/ is the stand-in's definition, mine/ the learner's own (Day 30).
NAMED = re.compile(
    r"`((?:notes|reports|tests|src|product|mine|rubrics)/[\w./-]+"
    r"|factory\.toml|harness\.toml|README\.md|AGENTS\.md)`"
)


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def headings(text: str) -> str:
    """Empty when the `## ` headings are the eight, in order; else why."""
    found = tuple(line[3:].strip() for line in text.splitlines()
                  if line.startswith("## "))  # fmt: skip
    if found == HEADINGS:
        return ""
    for n, want in enumerate(HEADINGS):
        if n >= len(found) or found[n] != want:
            got = found[n] if n < len(found) else "nothing"
            return f"heading {n + 1} is {got!r}, not {want!r}"
    return f"{len(found) - len(HEADINGS)} headings after the eighth"


def named(text: str) -> list[str]:
    """Every file the defense names in backticks, once each, in order."""
    return list(dict.fromkeys(NAMED.findall(text)))


def final_as_committed(repo: Path) -> str:
    """Empty when the final report is the one its single commit holds."""
    path = str(FINAL_JSON)
    commits = git(repo, "log", "--format=%H", "--", path).split()
    if len(commits) != 1:
        return f"{len(commits)} commits change {path}: the final runs once"
    then = git(repo, "show", f"{commits[0]}:{path}")
    now = (repo / FINAL_JSON).read_text(encoding="utf-8")
    old, new = sha256(then.encode()), sha256(now.encode())
    if old != new:
        return (f"sha256 {new[:12]} now, {old[:12]} as committed in "
                f"{commits[0][:12]}")  # fmt: skip
    return ""


def measured_rc(repo: Path) -> str:
    """Empty when the final measured the freeze that factory-rc1 holds."""
    report = json.loads((repo / FINAL_JSON).read_text(encoding="utf-8"))
    said = report["freeze"]["sha256"]
    if not git(repo, "tag", "--list", RC).strip():
        return f"no tag {RC}"
    held = sha256(git(repo, "show", f"{RC}:{FREEZE}").encode())
    if said != held:
        return f"the final measured {said[:12]}; {RC} holds {held[:12]}"
    return ""


def checklist(repo: Path = Path(".")) -> list[tuple[str, str]]:
    """(what is checked, "" or why it does not hold), in order."""
    if not (repo / DEFENSE).is_file():
        return [(f"{DEFENSE} exists", ELSEWHERE)]
    text = (repo / DEFENSE).read_text(encoding="utf-8")
    files = named(text)
    gone = [path for path in files if not (repo / path).exists()]
    rows = [
        (f"{DEFENSE}: the eight headings, in order", headings(text)),
        (f"{DEFENSE}: {len(files)} files named, all here",
         "missing: " + ", ".join(gone) if gone else ""),
        (f"{FINAL_JSON}: as its one commit holds it", ""),
        (f"{FINAL_JSON}: measured the freeze {RC} holds", ""),
    ]  # fmt: skip
    if not (repo / FINAL_JSON).is_file():
        rows[2] = (rows[2][0], "not here")
        return rows[:3]
    rows[2] = (rows[2][0], final_as_committed(repo))
    rows[3] = (rows[3][0], measured_rc(repo))
    return rows
