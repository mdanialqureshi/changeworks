"""The ``prepare`` job: fetch the approved spec, read readiness signs.

Runs in the implement run before ``implement`` (DESIGN §2.1 "GitHub
Actions", §3 "Readiness audit"), on the base SHA, with no secrets.

``python -m changeworks.jobs.prepare fetch --out DIR``
    Reads ``FETCH_URL``, ``ITEM`` and ``NONCE`` from the environment,
    fetches the implement payload once, checks its spec hash, and writes
    ``spec.md``, ``spec.sha256``, ``prompt.md``, ``runtime-signs.json``
    and ``meta.json`` to ``DIR``.

``python -m changeworks.jobs.prepare readiness --repo R [--signs F]``
    Checks signs 1-8 from files, takes any of signs 9-16 from ``F`` (a
    JSON object ``{"9": true, ...}``: runtime and governance signs are
    measured elsewhere and cached per SHA), and prints one JSON record:
    each sign, the level (:func:`changeworks.contract.readiness_level`)
    and the classes it unlocks. ``--out`` also writes it to a file.

The eight file signs generalise Day 16's (§3 "L1 files"), with paths
from ``factory.toml``'s ``[repo]`` table:

1. the map exists (``repo.map``, default ``AGENTS.md``);
2. it is at most 100 lines;
3. it names every code directory and the tests directory;
4. the check script exists (``repo.check_script``);
5. the map names the check script;
6. tests exist: a ``test_*.py`` or ``*_test.py`` under ``tests_dir``;
7. the lockfile exists (``repo.lockfile``, default ``uv.lock``);
8. ``.env`` is ignored: a non-negated ``.gitignore`` line matches it.

Rules decided where the design is silent:

* File signs are read, never run; a sign whose file is missing fails.
* Signs 1-8 always come from files; ``--signs`` may not set them.
* The prompt is the approved spec under a fixed preface; the raw issue
  never reaches it (§2.2 step 5, MJ-7).
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict

from changeworks.contract import allowed_classes, readiness_level
from changeworks.jobs import (
    ImplementPayload,
    JobError,
    Opener,
    RepoMap,
    fetch_payload,
    load_factory,
    require_env,
    write_json,
)

MAP_MAX_LINES = 100
FILE_SIGNS = tuple(range(1, 9))

PROMPT_PREFACE = """\
You are implementing one approved change in this repository. The spec
below was approved by a named person; do exactly what it says and
nothing else. Work only inside this repository. Do not edit anything
under .github/, .claude/, .mcp.json, CLAUDE.md, factory.toml or any
lockfile; do not add or change CI, test configuration or dependencies.
Run the repository's checks before you finish. When you are done, stop:
the factory turns your working tree into a patch and verifies it
separately.

--- approved spec ---
"""


class Sign(BaseModel):
    """One readiness sign and whether the repo shows it."""

    model_config = ConfigDict(frozen=True)
    number: int
    name: str
    ok: bool
    fix: str


def _text(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace")


def _env_ignored(gitignore: str | None) -> bool:
    for line in (gitignore or "").splitlines():
        pattern = line.strip()
        if not pattern or pattern.startswith(("#", "!")):
            continue
        pattern = pattern.lstrip("/").rstrip("/")
        if fnmatch.fnmatchcase(".env", pattern):
            return True
    return False


def _has_tests(repo: Path, tests_dir: str) -> bool:
    root = repo / tests_dir
    if not root.is_dir():
        return False
    return any(root.rglob("test_*.py")) or any(root.rglob("*_test.py"))


def file_signs(repo: Path, config: RepoMap) -> list[Sign]:
    """Signs 1-8, read from files in ``repo``. Nothing is run."""
    guide = _text(repo / config.map)
    lines = len(guide.splitlines()) if guide else 0
    names_places = guide is not None and all(
        place in guide for place in (*config.code_dirs, config.tests_dir)
    )
    places = ", ".join((*config.code_dirs, config.tests_dir))
    checks = [
        (guide is not None, f"{config.map} exists", f"write {config.map}"),
        (
            0 < lines <= MAP_MAX_LINES,
            f"{config.map} is at most {MAP_MAX_LINES} lines",
            "cut it down",
        ),
        (names_places, f"the map names {places}", "name them in the map"),
        (
            (repo / config.check_script).is_file(),
            f"{config.check_script} exists",
            f"write {config.check_script}",
        ),
        (
            guide is not None and config.check_script in guide,
            f"the map names {config.check_script}",
            f"name {config.check_script} in {config.map}",
        ),
        (
            _has_tests(repo, config.tests_dir),
            f"tests exist under {config.tests_dir}",
            "write a first test",
        ),
        (
            (repo / config.lockfile).is_file(),
            f"{config.lockfile} is committed",
            f"commit {config.lockfile}",
        ),
        (
            _env_ignored(_text(repo / ".gitignore")),
            ".env is ignored by git",
            "add .env to .gitignore",
        ),
    ]
    return [
        Sign(number=n, name=name, ok=ok, fix=fix)
        for n, (ok, name, fix) in zip(FILE_SIGNS, checks, strict=True)
    ]


def readiness(
    repo: Path, extra: Mapping[int, bool] | None = None
) -> dict[str, Any]:
    """The readiness record: signs, level and unlocked classes."""
    config = load_factory(repo)
    signs = file_signs(repo, config.repo)
    extra = dict(extra or {})
    bad = sorted(n for n in extra if n in FILE_SIGNS or not 9 <= n <= 16)
    if bad:
        raise JobError("bad-signs", f"--signs may set only 9-16, not {bad}")
    states = {s.number: s.ok for s in signs} | extra
    level = readiness_level(states)
    return {
        "signs": [s.model_dump() for s in signs],
        "runtime_signs": {str(n): ok for n, ok in sorted(extra.items())},
        "level": int(level),
        "unlocks": sorted(str(c) for c in allowed_classes(level)),
    }


def build_prompt(spec: str) -> str:
    """The implement prompt: a fixed preface and the approved spec."""
    return PROMPT_PREFACE + spec.rstrip("\n") + "\n"


def fetch(
    out: Path, env: Mapping[str, str], opener: Opener | None = None
) -> ImplementPayload:
    """Fetch the implement payload once and write its files to ``out``."""
    data = fetch_payload(
        require_env(env, "FETCH_URL"),
        item=require_env(env, "ITEM"),
        stage="implement",
        nonce=require_env(env, "NONCE"),
        opener=opener,
    )
    try:
        payload = ImplementPayload.model_validate(data)
    except ValueError as exc:
        raise JobError("bad-payload", f"implement payload: {exc}") from exc
    if payload.item != env["ITEM"]:
        raise JobError("bad-payload", "payload is for another item")
    out.mkdir(parents=True, exist_ok=True)
    (out / "spec.md").write_text(payload.spec, encoding="utf-8")
    (out / "spec.sha256").write_text(payload.spec_sha256 + "\n")
    (out / "prompt.md").write_text(
        build_prompt(payload.spec), encoding="utf-8"
    )
    write_json(
        out / "runtime-signs.json",
        {str(k): v for k, v in payload.runtime_signs.items()},
    )
    write_json(
        out / "meta.json",
        {"item": payload.item, "task_class": str(payload.task_class)},
    )
    return payload


def _read_signs(path: Path | None) -> dict[int, bool]:
    if path is None or not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not all(
        isinstance(v, bool) for v in raw.values()
    ):
        raise JobError("bad-signs", "signs file must map numbers to bools")
    try:
        return {int(k): v for k, v in raw.items()}
    except ValueError as exc:
        raise JobError("bad-signs", "sign keys must be numbers") from exc


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    opener: Opener | None = None,
) -> int:
    """CLI entry point; returns the exit code."""
    parser = argparse.ArgumentParser(prog="changeworks.jobs.prepare")
    sub = parser.add_subparsers(dest="command", required=True)
    fetch_cmd = sub.add_parser("fetch")
    fetch_cmd.add_argument("--out", type=Path, required=True)
    ready = sub.add_parser("readiness")
    ready.add_argument("--repo", type=Path, default=Path("."))
    ready.add_argument("--signs", type=Path)
    ready.add_argument("--out", type=Path)
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    try:
        if args.command == "fetch":
            payload = fetch(args.out, env, opener)
            print(json.dumps({"item": payload.item, "fetched": True}))
        else:
            record = readiness(args.repo, _read_signs(args.signs))
            if args.out:
                write_json(args.out, record)
            print(json.dumps(record, sort_keys=True))
    except JobError as exc:
        print(f"::error::prepare {exc.code}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
