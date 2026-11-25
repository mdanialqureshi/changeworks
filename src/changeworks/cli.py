"""The `changeworks` command (DESIGN §2.8 "CLI").

Each subcommand is a thin wrapper: the work lives in `changeworks.ops`
(and later `observe`, `bench`), which take the AWS session and command
runner as arguments so tests never reach a network.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

REGION = "us-east-1"
ROOT = Path.cwd()


def _session() -> Any:
    import boto3

    return boto3.Session(region_name=REGION)


def _run_capture(argv: Sequence[str]) -> tuple[int, str]:
    done = subprocess.run(
        list(argv), capture_output=True, text=True, check=False
    )
    return done.returncode, done.stdout + done.stderr


def _run_live(argv: Sequence[str]) -> int:
    return subprocess.run(list(argv), check=False).returncode


def cmd_doctor(args: argparse.Namespace) -> int:
    from changeworks.ops.doctor import doctor, report

    checks = doctor(
        _session(),
        _run_capture,
        root=ROOT,
        workflow=Path(args.workflow) if args.workflow else None,
    )
    ok, text = report(checks)
    print(text)
    return 0 if ok else 1


def cmd_pause(args: argparse.Namespace) -> int:
    from changeworks.ops.switch import SwitchError, pause

    try:
        result = pause(_session())
    except SwitchError as exc:
        print(f"pause: {exc}", file=sys.stderr)
        return 1
    print("paused: new items and dispatches stop at the next check")
    if result.running:
        print(
            f"{len(result.running)} execution(s) still running; each "
            "stops after its current stage: " + ", ".join(result.running)
        )
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    from changeworks.ops.switch import SwitchError, resume

    try:
        resume(_session())
    except SwitchError as exc:
        print(f"resume: {exc}", file=sys.stderr)
        return 1
    print("running: gate approvals sent while paused must be sent again")
    return 0


def cmd_destroy(args: argparse.Namespace) -> int:
    from changeworks.ops.destroy import audit, destroy

    session = _session()
    if args.audit_only:
        result = audit(session)
    else:
        result = destroy(
            session, _run_live, include_bootstrap=args.include_bootstrap
        )
    print(result.summary())
    return 0 if result.clean else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="changeworks",
        description="Issues to verified pull requests.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("doctor", help="is it safe to deploy and run?")
    p.add_argument("--workflow", help="lint this workflow file too")
    p.set_defaults(func=cmd_doctor)

    p = sub.add_parser("pause", help="stop new items and dispatches")
    p.set_defaults(func=cmd_pause)

    p = sub.add_parser("resume", help="clear the pause flag")
    p.set_defaults(func=cmd_resume)

    p = sub.add_parser(
        "destroy", help="destroy everything, then audit for leftovers"
    )
    p.add_argument(
        "--audit-only", action="store_true", help="only run the audit"
    )
    p.add_argument(
        "--include-bootstrap",
        action="store_true",
        help="also remove the CDK bootstrap stack (CDKToolkit)",
    )
    p.set_defaults(func=cmd_destroy)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
