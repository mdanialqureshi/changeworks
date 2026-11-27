"""Write a repo's first readiness record from a local audit.

DESIGN §3 "Readiness audit". Intake reads ``READY#<repoId>`` at the
default branch's head SHA, else ``LATEST``, and refuses every item
``R-NOT-READY`` when there is none (``stages/intake.py``). The implement
run's ``prepare`` job keeps the record fresh afterwards, but the first
item never reaches implement without one. This script audits a local
clone with the same code ``prepare`` runs and writes that record::

    uv run python scripts/seed_readiness.py --repo ../target \\
        --repo-id 123456 --signs runtime-signs.json

It writes ``READY#<repoId>`` / ``<sha>`` and ``LATEST`` with the fields
``changeworks.lambdas.store`` writes after an implement run: ``level``,
``unlocks``, ``signs``, ``sha``, ``execution`` and ``at``.

Rules decided here (the design is silent):

- **Signs 1-8 are read from the files** by
  ``changeworks.jobs.prepare.readiness``; signs 9-16 (runtime and
  governance) come only from ``--signs``, a JSON object such as
  ``{"9": true, "10": true, "11": true, "12": true}``, exactly as
  ``prepare readiness --signs`` takes them. They are measured by you:
  the check passes on a clean clone in under 10 minutes (9), twice with
  the same result (10), with no network beyond the package registry
  (11); ruleset, CODEOWNERS, forms, licence and read-only CI (12-16).
- **The SHA is the clone's ``HEAD``** (``git rev-parse HEAD``), and the
  working tree must be clean (``git status --porcelain`` empty): the
  record claims that commit, so local edits would make it a lie. Push
  the commit and make it the default branch's head, or the record
  is found only as ``LATEST``.
- ``execution`` is ``seed`` (no work item produced it).
- **Below L2 it still writes**, because the record is the truth, and
  says that every item will be refused ``R-NOT-READY`` until a better
  audit replaces it.
- ``--dry-run`` audits and prints the record without writing it.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from changeworks.jobs import JobError
from changeworks.jobs.prepare import readiness
from changeworks.stages import LATEST, iso, ready_pk
from changeworks.state.table import TableLike

REGION = "us-east-1"
TABLE = "changeworks"
MIN_LEVEL = 2
_SHA_RE = re.compile(r"[0-9a-f]{40}")

#: run(argv) -> (exit code, stdout+stderr)
Runner = Callable[[Sequence[str]], tuple[int, str]]


class ReadinessError(RuntimeError):
    """The record cannot be written; the message says why."""


def head_sha(repo: Path, run: Runner) -> str:
    """The clone's ``HEAD``, refusing a dirty working tree."""
    code, text = run(["git", "-C", str(repo), "rev-parse", "HEAD"])
    sha = text.strip()
    if code != 0 or not _SHA_RE.fullmatch(sha):
        raise ReadinessError(f"{repo} is not a git clone with a commit")
    code, text = run(["git", "-C", str(repo), "status", "--porcelain"])
    if code != 0:
        raise ReadinessError(f"git status failed in {repo}")
    if text.strip():
        raise ReadinessError(
            f"{repo} has uncommitted changes: the record would not match "
            f"{sha[:12]}"
        )
    return sha


def read_signs(path: Path | None) -> dict[int, bool]:
    """Signs 9-16 from a JSON file (``{"9": true, ...}``)."""
    if path is None:
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReadinessError(f"cannot read {path}: {exc}") from None
    if not isinstance(raw, dict) or not all(
        isinstance(v, bool) for v in raw.values()
    ):
        raise ReadinessError("--signs must map sign numbers to true/false")
    try:
        return {int(k): v for k, v in raw.items()}
    except ValueError:
        raise ReadinessError("sign keys must be numbers") from None


def record_fields(
    audit: dict[str, Any], sha: str, now: datetime
) -> dict[str, Any]:
    """The fields ``store`` writes for a readiness record."""
    return {
        "level": int(audit["level"]),
        "unlocks": [str(c) for c in audit.get("unlocks") or []],
        "signs": list(audit.get("signs") or []),
        # signs 9-16 as measured: the holdout Lambda passes them to every
        # implement run, so its re-audit keeps this level (store.py)
        "runtime_signs": dict(audit.get("runtime_signs") or {}),
        "sha": sha,
        "execution": "seed",
        "at": iso(now),
    }


def seed(
    table: TableLike | None,
    repo: Path,
    repo_id: int,
    run: Runner,
    *,
    signs: dict[int, bool] | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> dict[str, Any]:
    """Audit ``repo`` and write the record (``table`` None: dry run)."""
    if repo_id < 1:
        raise ReadinessError("the repo ID is a positive number")
    sha = head_sha(repo, run)
    try:
        audit = readiness(repo, signs or {})
    except JobError as exc:
        raise ReadinessError(str(exc)) from None
    fields = record_fields(audit, sha, now())
    if table is not None:
        for sk in (sha, LATEST):
            table.put({"pk": ready_pk(repo_id), "sk": sk, **fields})
    return fields


def _run(argv: Sequence[str]) -> tuple[int, str]:
    done = subprocess.run(
        list(argv), capture_output=True, text=True, check=False
    )
    return done.returncode, done.stdout + done.stderr


def _table(name: str) -> TableLike:
    import boto3

    from changeworks.state.dynamo import DynamoTable

    client = boto3.Session(region_name=REGION).client("dynamodb")
    return DynamoTable(name, client)


def main(
    argv: Sequence[str] | None = None,
    run: Runner = _run,
    table: Callable[[str], TableLike] = _table,
) -> int:
    parser = argparse.ArgumentParser(
        prog="seed_readiness.py",
        description=(
            "Audit a local clone and write its first READY#<repoId> record."
        ),
    )
    parser.add_argument("--repo", type=Path, default=Path("."))
    parser.add_argument("--repo-id", type=int, required=True)
    parser.add_argument(
        "--signs", type=Path, help="JSON of signs 9-16 you measured"
    )
    parser.add_argument("--table", default=TABLE)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        signs = read_signs(args.signs)
        fields = seed(
            None if args.dry_run else table(args.table),
            args.repo,
            args.repo_id,
            run,
            signs=signs,
        )
    except ReadinessError as exc:
        print(f"seed_readiness: {exc}", file=sys.stderr)
        return 1
    failed = [s["number"] for s in fields["signs"] if not s.get("ok")]
    verb = "would write" if args.dry_run else "wrote"
    print(
        f"{verb} READY#{args.repo_id} {fields['sha'][:12]} and LATEST: "
        f"level L{fields['level']}, unlocks "
        f"{', '.join(fields['unlocks']) or 'nothing'}"
    )
    if failed:
        print(f"file signs failing: {failed}")
    if fields["level"] < MIN_LEVEL:
        print(
            f"below L{MIN_LEVEL}: every item will be refused R-NOT-READY "
            "until a better audit replaces this record"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
