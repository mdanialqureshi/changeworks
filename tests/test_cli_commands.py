"""The CLI wiring of replay, status, cost, metrics, autonomy, history,
cloud-check and bench (DESIGN §2.8). No AWS, no network."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from changeworks import cli
from tests.ops.test_ops import FakeClient, FakeSession, NotFound

TASKS = Path(__file__).parent / "fixtures" / "bench" / "tasks"


def nothing_deployed() -> FakeSession:
    def gone(**_: Any) -> None:
        raise NotFound("gone")

    class Pager:
        def paginate(self, **_: Any) -> Any:
            gone()

    sfn = FakeClient({})
    sfn.get_paginator = lambda name: Pager()  # type: ignore[method-assign]
    return FakeSession(
        {
            "cloudformation": FakeClient({"describe_stacks": gone}),
            "sts": FakeClient(
                {"get_caller_identity": {"Account": "123456789012"}}
            ),
            "stepfunctions": sfn,
        }
    )


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli, "_session", nothing_deployed)

    def no_gh(argv: Any) -> tuple[int, str]:
        raise AssertionError(f"ran {argv}")

    monkeypatch.setattr(cli, "_run_capture", no_gh)


def test_every_command_is_wired() -> None:
    parser = cli.build_parser()
    choices = parser._subparsers._group_actions[0].choices  # type: ignore[union-attr]
    for name in (
        "replay",
        "status",
        "cost",
        "metrics",
        "autonomy",
        "history",
        "cloud-check",
        "bench",
    ):
        assert name in choices


def test_replay_runs_a_script_and_exports(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "w01.jsonl"
    assert cli.main(["replay", "W-01", "--export", str(out)]) == 0
    text = capsys.readouterr().out
    assert "replay W-01: as scripted (expected merged)" in text
    assert out.is_file() and (tmp_path / "w01.labels.jsonl").is_file()
    assert cli.main(["metrics", "--from", str(out)]) == 0
    assert "resolved (merged)    1/1" in capsys.readouterr().out


def test_replay_unknown_script(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["replay", "W-99"]) == 2
    assert "no replay script 'W-99'" in capsys.readouterr().err


def test_read_only_commands_with_nothing_deployed(
    offline: None, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["cost"]) == 0
    text = capsys.readouterr().out
    assert "nothing deployed" in text
    assert "AWS month to date: 0.00 USD (nothing deployed)" in text
    assert cli.main(["status"]) == 0
    assert "status: nothing deployed" in capsys.readouterr().out
    assert cli.main(["metrics"]) == 0
    assert "metrics: nothing deployed" in capsys.readouterr().out
    assert cli.main(["autonomy"]) == 0
    assert capsys.readouterr().out.strip() == "autonomy: nothing deployed"
    assert cli.main(["history", "--remote"]) == 0
    assert "nothing deployed" in capsys.readouterr().out


def test_history_needs_remote() -> None:
    with pytest.raises(SystemExit):
        cli.main(["history"])


def test_metrics_from_a_missing_file(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert cli.main(["metrics", "--from", "/nonexistent/h.jsonl"]) == 1
    assert capsys.readouterr().err.startswith("metrics:")


def test_bench_dry_run_and_minutes_refusal(
    offline: None, capsys: pytest.CaptureFixture[str]
) -> None:
    base = ["bench", "--repo", "me/bench", "--tasks", str(TASKS)]
    assert cli.main([*base, "--minutes-left", "26", "--dry-run"]) == 0
    text = capsys.readouterr().out
    assert "3 task(s) x 1; Actions minutes: ok: 26 minutes left" in text
    assert "dry run: nothing filed" in text
    assert cli.main([*base, "--minutes-left", "25"]) == 1
    assert "REFUSED: 25 minutes left" in capsys.readouterr().out
    assert (
        cli.main(
            [*base, "--task", "sb-03", "--minutes-left", "2", "--dry-run"]
        )
        == 0
    )
    assert cli.main(["bench", "--repo", "a/b", "--tasks", "/nonexistent"]) == 2


def test_cloud_check_is_wired(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from changeworks.ops import cloudcheck

    seen: dict[str, Any] = {}

    def fake(session: Any, gh: Any, **kwargs: Any) -> Any:
        seen.update(kwargs)
        return SimpleNamespace(ok=True, summary=lambda: "cloud-check: green")

    monkeypatch.setattr(cloudcheck, "cloud_check", fake)
    monkeypatch.setattr(cli, "_session", lambda: None)
    assert (
        cli.main(["cloud-check", "--repo", "me/demo", "--timeout", "5"]) == 0
    )
    assert seen == {"repo": "me/demo", "table_name": None, "timeout_s": 300}
    assert "cloud-check: green" in capsys.readouterr().out


def _raising(code: str):
    from botocore.exceptions import ClientError

    def run(args: object) -> int:
        raise ClientError(
            {"Error": {"Code": code, "Message": "x"}}, "ListExecutions"
        )

    return run


def test_an_expired_sign_in_mid_command_says_how_to_sign_in_again(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Build test #4: an `aws login` session ran out during cloud-check.
    monkeypatch.setattr(
        cli, "cmd_cloud_check", _raising("ExpiredTokenException")
    )
    assert cli.main(["cloud-check", "--repo", "o/r"]) == 2
    err = capsys.readouterr().err
    assert err.startswith(
        "error: your AWS sign-in has expired: run `aws login"
    )
    assert err.rstrip().endswith("then run the command again")


def test_other_aws_errors_are_not_reported_as_an_expired_sign_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from botocore.exceptions import ClientError

    monkeypatch.setattr(cli, "cmd_cloud_check", _raising("AccessDenied"))
    with pytest.raises(ClientError):
        cli.main(["cloud-check", "--repo", "o/r"])


def test_doctor_with_an_unknown_profile_prints_rows_not_a_traceback(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AWS_PROFILE", "no-such-profile-here")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/nonexistent/config")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/nonexistent/creds")
    monkeypatch.setattr(cli, "_run_capture", lambda argv: (1, ""))
    assert type(cli._session()).__name__ == "MissingProfile"
    assert cli.main(["doctor"]) == 1
    out = capsys.readouterr().out
    assert (
        "FAIL aws profile: no-such-profile-here (from AWS_PROFILE): "
        "no such profile in your AWS config: run `aws login --profile "
        "changeworks`"
    ) in out
    assert out.rstrip().endswith("doctor: not ready")
