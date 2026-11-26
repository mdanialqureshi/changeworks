"""Load a holdout set into the factory's table for one base SHA.

DESIGN §2.1 "Holdout-fetch Lambda", §2.2 step 7, §5 "Keeping answers
from the agent". Verify runs the holdout tests offline; the agent never
sees them. They live only in DynamoDB and reach a job only through
holdout-fetch's single-use nonce::

    uv run python scripts/seed_holdouts.py --dir path/to/holdout \\
        --repo-id 123456 --sha <40-hex base SHA>

It writes ``HOLDOUT#<repoId>`` / ``SET#<sha>`` and ``SET#LATEST``, each
with ``tests`` (``{relative path: text}``) and ``ids`` (pytest IDs
relative to the holdout directory), the two fields
``changeworks.lambdas.holdout`` serves. Holdout-fetch reads
``SET#<base_sha>`` first and falls back to ``SET#LATEST``.

Rules decided here (the design is silent):

- **Every ``*.py`` under the directory is part of the set** (helpers and
  ``conftest.py`` too), except ``__pycache__``. Each path must be safe
  the way ``jobs.VerifyPayload`` checks it: relative, ``.py``, no empty,
  ``.`` or ``..`` part, no backslash. Files must be UTF-8.
- **IDs are collected statically**, as pytest would by default: in
  files named ``test_*.py`` or ``*_test.py``, top-level ``test*``
  functions and ``test*`` methods of top-level ``Test*`` classes.
  Nothing is imported or run. ``--ids`` replaces the list; each ID must
  name a file of the set.
- **No empty set.** No tests or no IDs is refused: verify never runs
  without holdouts (holdout-fetch answers 403).
- **Size.** The item must stay under DynamoDB's 400 KB item limit; the
  set is refused above 350,000 bytes of text, with room for the keys.
- **The text is never printed**, only paths, counts and IDs.
- ``--dry-run`` reads and checks everything and writes nothing.
- The table is ``changeworks`` in us-east-1 (``--table`` to change),
  written as you (``aws login``); the Lambdas' roles cannot.
"""

from __future__ import annotations

import argparse
import sys
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

from changeworks.state.holdouts import (  # noqa: F401 - re-exported
    MAX_TEXT_BYTES,
    HoldoutError,
    HoldoutSet,
    build_set,
    collect_ids,
    is_test_file,
    items,
    read_tests,
    safe_path,
)
from changeworks.state.table import TableLike

REGION = "us-east-1"
TABLE = "changeworks"


def seed(
    table: TableLike,
    root: Path,
    repo_id: int,
    sha: str,
    *,
    ids: Sequence[str] | None = None,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    dry_run: bool = False,
) -> HoldoutSet:
    held = build_set(root, ids)
    for item in items(held, repo_id, sha, now()):
        if not dry_run:
            table.put(item)
    return held


def _table(name: str) -> TableLike:
    import boto3

    from changeworks.state.dynamo import DynamoTable

    client = boto3.Session(region_name=REGION).client("dynamodb")
    return DynamoTable(name, client)


def main(
    argv: Sequence[str] | None = None,
    table: Callable[[str], TableLike] = _table,
) -> int:
    parser = argparse.ArgumentParser(
        prog="seed_holdouts.py",
        description="Load a holdout set into HOLDOUT#<repoId> for a SHA.",
    )
    parser.add_argument("--dir", type=Path, required=True)
    parser.add_argument("--repo-id", type=int, required=True)
    parser.add_argument("--sha", required=True, help="the base commit")
    parser.add_argument(
        "--ids", help="comma-separated pytest IDs (default: collected)"
    )
    parser.add_argument("--table", default=TABLE)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    ids = args.ids.split(",") if args.ids else None
    try:
        target = None if args.dry_run else table(args.table)
        held = seed(
            target,  # type: ignore[arg-type]
            args.dir,
            args.repo_id,
            args.sha,
            ids=ids,
            dry_run=args.dry_run,
        )
    except HoldoutError as exc:
        print(f"seed_holdouts: {exc}", file=sys.stderr)
        return 1
    verb = "would write" if args.dry_run else "wrote"
    print(
        f"{verb} HOLDOUT#{args.repo_id} SET#{args.sha} and SET#LATEST: "
        f"{len(held.tests)} file(s), {held.size} bytes, "
        f"{len(held.ids)} ID(s)"
    )
    for test_id in held.ids:
        print(f"  {test_id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
