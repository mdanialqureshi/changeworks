"""The ``think`` job's fetch: a prompt and a JSON schema, once.

DESIGN §2.1 "Lambda stages", §2.4 "Injection". A think run is one
tool-less, checkout-free ``claude -p`` call for a model stage (triage or
the spec draft). The job holds no checkout and no GitHub token; this
step fetches the prompt (the untrusted text is already fenced inside it)
and the schema with the single-use nonce, and the next step runs Claude
Code with ``--tools ""`` and ``--json-schema``. ``report`` then sends
the raw structured output back (:func:`changeworks.jobs.report.
build_think`).

``python -m changeworks.jobs.think fetch --out DIR``
    Reads ``FETCH_URL``, ``ITEM`` and ``NONCE`` from the environment,
    fetches the :class:`~changeworks.jobs.ThinkPayload` once, and writes
    ``prompt.md``, ``schema.json`` and ``meta.json`` to ``DIR``.

Rules decided where the design is silent:

* The payload must be for this run's item, like ``prepare``'s.
* ``schema.json`` is written compact (one line), so the workflow passes
  it to ``--json-schema`` as one argument.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from changeworks.jobs import (
    JobError,
    Opener,
    ThinkPayload,
    fetch_payload,
    require_env,
    write_json,
)


def fetch(
    out: Path, env: Mapping[str, str], opener: Opener | None = None
) -> ThinkPayload:
    """Fetch the think payload once and write its files to ``out``."""
    data = fetch_payload(
        require_env(env, "FETCH_URL"),
        item=require_env(env, "ITEM"),
        stage="think",
        nonce=require_env(env, "NONCE"),
        opener=opener,
    )
    try:
        payload = ThinkPayload.model_validate(data)
    except ValueError as exc:
        raise JobError("bad-payload", f"think payload: {exc}") from exc
    if payload.item != env["ITEM"]:
        raise JobError("bad-payload", "payload is for another item")
    out.mkdir(parents=True, exist_ok=True)
    (out / "prompt.md").write_text(payload.prompt, encoding="utf-8")
    schema = json.loads(payload.schema_)
    (out / "schema.json").write_text(
        json.dumps(schema, separators=(",", ":"), sort_keys=True) + "\n",
        encoding="utf-8",
    )
    write_json(out / "meta.json", {"item": payload.item, "stage": "think"})
    return payload


def main(
    argv: Sequence[str] | None = None,
    env: Mapping[str, str] | None = None,
    opener: Opener | None = None,
) -> int:
    """CLI entry point; returns the exit code."""
    parser = argparse.ArgumentParser(prog="changeworks.jobs.think")
    sub = parser.add_subparsers(dest="command", required=True)
    fetch_cmd = sub.add_parser("fetch")
    fetch_cmd.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    try:
        payload = fetch(args.out, env, opener)
    except JobError as exc:
        print(f"::error::think {exc.code}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"item": payload.item, "fetched": True}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
