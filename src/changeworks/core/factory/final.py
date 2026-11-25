"""Day 28: what `factory freeze` records, and what `factory bench --final`
refuses without. Given on Day 28 because a freeze covers this file too:
code added after the freeze would be a change to the frozen tree. The
final benchmark is run on Day 29, once.

The freeze holds the SHA-256 of every file under src/, of factory.toml,
harness.toml and the rubrics; one SHA-256 of the lines of the kit's
MANIFEST.sha256 for the folders a factory command reads; and the
fingerprint of the sealed list as the kit published it in
bench/final.sha256. The sealed list itself is opened by one command
only, `factory bench --final`, and only after every other check passed.
"""

import hashlib
import json
import shutil
from collections.abc import Callable
from pathlib import Path

from changeworks.core.factory.bench import play_run
from changeworks.core.factory.freeze import changed, fingerprints
from changeworks.core.factory.history import Event, read, record

FREEZE = Path("reports") / "factory-freeze.json"
FINAL_JSON = Path("reports") / "factory-final.json"
FINAL_MD = Path("reports") / "factory-final.md"
FINAL_HISTORY = Path("history") / "bench-final.jsonl"
SEALED = Path("bench") / "final.sealed.json"  # in the kit
PUBLISHED = Path("bench") / "final.sha256"  # in the kit
# The kit's folders a factory command reads. given/, checkpoints/,
# worksheets/ and tools/ are for people and for building the kit.
KIT_READS = (
    "backlogs/", "bench/", "expected.json", "inbox/", "labels/",
    "practice/", "rubrics/", "scripted/", "seed/", "signals/", "skills/",
    "tasks/",
)  # fmt: skip
ABOUT = (
    "Written by `factory freeze` (Month 4, Day 28): the SHA-256 of every "
    "file that decides how a run of this factory ends, of the kit's files "
    "a factory command reads (the lines of its MANIFEST.sha256 for those "
    "folders), and the sealed list's fingerprint as the kit published it. "
    "`factory bench --final` refuses to run while any of them differs."
)


def frozen_paths() -> list[Path]:
    """The files of this folder a freeze covers. Python's caches are not,
    nor files whose name starts with a dot (.DS_Store): no module does."""
    found = [
        path
        for path in Path("src").rglob("*")
        if path.is_file()
        and "__pycache__" not in path.parts
        and not path.name.startswith(".")
    ]
    found += [Path(name) for name in ("factory.toml", "harness.toml")]
    found += [p for p in Path("rubrics").glob("*") if p.is_file()]
    return sorted(path for path in found if path.is_file())


def kit_fingerprint(kit: Path) -> str:
    """One SHA-256 of the MANIFEST.sha256 lines for the folders it reads."""
    lines = (kit / "MANIFEST.sha256").read_text(encoding="utf-8").splitlines()
    kept = [line for line in lines if line[66:].startswith(KIT_READS)]
    return hashlib.sha256("\n".join(kept).encode()).hexdigest()


def published(kit: Path) -> str:
    """The sealed list's SHA-256 as the kit published it."""
    text = (kit / PUBLISHED).read_text(encoding="utf-8").split()
    if not text or len(text[0]) != 64:
        raise ValueError(f"{kit / PUBLISHED} holds no SHA-256")
    return text[0]


def freeze_record(kit: Path) -> dict:
    """What `factory freeze` writes. No time and no name: only contents."""
    return {
        "about": ABOUT,
        "files": fingerprints(frozen_paths()),
        "kit": {"manifest": kit_fingerprint(kit), "reads": list(KIT_READS)},
        "sealed": published(kit),
    }


def read_freeze() -> dict:
    if not FREEZE.is_file():
        raise FileNotFoundError(
            f"no {FREEZE}: the final benchmark measures a frozen tree "
            "(`factory freeze`, Day 28)"
        )
    return json.loads(FREEZE.read_text(encoding="utf-8"))


def refusals(record: dict, kit: Path) -> list[str]:
    """Every reason not to run the final benchmark now, each one named.

    The sealed list is fingerprinted only when nothing else refuses.
    """
    found = [
        f"not the frozen tree: {line}"
        for line in changed(record["files"], fingerprints(frozen_paths()))
    ]
    if kit_fingerprint(kit) != record["kit"]["manifest"]:
        found.append(
            "the kit's files a factory reads differ from the freeze "
            "(MANIFEST.sha256)"
        )
    if published(kit) != record["sealed"]:
        found.append(f"{PUBLISHED} of the kit is not the one frozen")
    if FINAL_JSON.exists():
        found.append(f"{FINAL_JSON} exists: the final benchmark runs once")
    if not found:
        sealed = hashlib.sha256((kit / SEALED).read_bytes()).hexdigest()
        if sealed != record["sealed"]:
            found.append(
                f"{SEALED} is not the list the kit published in {PUBLISHED}"
            )
    return found


def play_final(kit: Path, command: Callable[[list[str]], int]) -> list[dict]:
    """Play every run of the sealed list once; gather their events."""
    rows = json.loads((kit / SEALED).read_text(encoding="utf-8"))["runs"]
    home = Path("runs") / "bench-final"
    shutil.rmtree(home, ignore_errors=True)
    FINAL_HISTORY.unlink(missing_ok=True)  # no report yet: no run counted
    for row in rows:
        for event in read(play_run(row, home, kit, [], command)):
            named = {**event.model_dump(), "run": row["name"]}
            record(FINAL_HISTORY, Event.model_validate(named))
    return rows
