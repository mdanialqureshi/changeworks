"""The prepare job: readiness signs 1-8 and the spec fetch (DESIGN §3)."""

import io
import json
from pathlib import Path
from typing import Any, Self

import pytest
from jobhelpers import ITEM, NONCE, SPEC, spec_fields, write

from changeworks.contract import ReadinessLevel, TaskClass
from changeworks.jobs import (
    DEFAULT_BUDGETS,
    FactoryConfig,
    JobError,
    RepoMap,
    load_factory,
)
from changeworks.jobs.prepare import (
    PROMPT_PREFACE,
    build_prompt,
    fetch,
    file_signs,
    main,
    readiness,
)

URL = "https://fetch.example.test/"
ENV = {"FETCH_URL": URL, "ITEM": ITEM, "NONCE": NONCE}


class FakeResponse(io.BytesIO):
    def __enter__(self) -> Self:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def opener_for(payload: dict[str, Any], seen: list[Any] | None = None):
    def opener(request: Any, timeout: float) -> FakeResponse:
        if seen is not None:
            seen.append((request, timeout))
        return FakeResponse(json.dumps(payload).encode())

    return opener


# --- readiness signs ---------------------------------------------------------


def test_ready_repo_shows_all_eight_file_signs(repo: Path) -> None:
    signs = file_signs(repo, RepoMap())
    assert [s.number for s in signs] == list(range(1, 9))
    assert all(s.ok for s in signs), [s for s in signs if not s.ok]


def test_runtime_signs_from_the_flag_reach_l2(repo: Path) -> None:
    files_only = readiness(repo)
    assert files_only["level"] == ReadinessLevel.L1
    assert files_only["unlocks"] == []
    record = readiness(repo, {9: True, 10: True, 11: True})
    assert record["level"] == ReadinessLevel.L2
    assert "small-feature" not in record["unlocks"]
    assert "bug" in record["unlocks"]


def test_missing_map_fails_four_signs(repo: Path) -> None:
    (repo / "AGENTS.md").unlink()
    failed = {s.number for s in file_signs(repo, RepoMap()) if not s.ok}
    assert failed == {1, 2, 3, 5}
    assert readiness(repo)["level"] == ReadinessLevel.NONE


def test_long_map_and_unnamed_places(repo: Path) -> None:
    write(repo, {"AGENTS.md": "scripts/check.sh\n" + "line\n" * 120})
    failed = {s.number for s in file_signs(repo, RepoMap()) if not s.ok}
    assert failed == {2, 3}


@pytest.mark.parametrize(
    ("gitignore", "ok"),
    [
        (".env\n", True),
        ("/.env\n", True),
        (".env*\n", True),
        ("*.env\n", True),
        ("# .env\n", False),
        ("!.env\n", False),
        (".envrc\n", False),
        ("", False),
    ],
)
def test_env_ignored_sign(repo: Path, gitignore: str, ok: bool) -> None:
    write(repo, {".gitignore": gitignore})
    sign = file_signs(repo, RepoMap())[7]
    assert sign.number == 8 and sign.ok is ok


def test_paths_come_from_factory_toml(repo: Path) -> None:
    write(
        repo,
        {
            "factory.toml": (
                'version = 1\n[repo]\nmap = "docs/MAP.md"\n'
                'check_script = "bin/check"\ncode_dirs = ["lib/"]\n'
            ),
            "docs/MAP.md": "lib/ and tests/; run bin/check\n",
            "bin/check": "#!/bin/sh\n",
        },
    )
    assert all(s.ok for s in file_signs(repo, load_factory(repo).repo))


def test_signs_flag_may_not_set_file_signs(repo: Path) -> None:
    with pytest.raises(JobError, match="9-16"):
        readiness(repo, {3: True})
    with pytest.raises(JobError):
        readiness(repo, {17: True})


# --- factory.toml ------------------------------------------------------------


def test_template_factory_toml_matches_defaults(tmp_path: Path) -> None:
    template = Path(__file__).parents[2] / "templates" / "factory.toml"
    (tmp_path / "factory.toml").write_text(template.read_text())
    config = load_factory(tmp_path)
    assert config.repo == RepoMap()
    for cls in TaskClass:
        assert config.budget(cls) == DEFAULT_BUDGETS[cls]


def test_missing_factory_toml_means_defaults(tmp_path: Path) -> None:
    assert load_factory(tmp_path) == FactoryConfig()


BUDGET = (
    "[budgets.bug]\nfiles=1\nlines=1\nturns={turns}\ntokens=1\n"
    "minutes=1\nusd={usd}\n"
)


@pytest.mark.parametrize(
    "body",
    [
        "version = 2\n",
        BUDGET.format(turns=41, usd=0.1),
        BUDGET.format(turns=1, usd=1.0),
        "surprise = true\n",
        "not toml = = =\n",
    ],
)
def test_bad_factory_toml(tmp_path: Path, body: str) -> None:
    (tmp_path / "factory.toml").write_text(body)
    with pytest.raises(JobError):
        load_factory(tmp_path)


# --- fetch -------------------------------------------------------------------


def payload(**overrides: Any) -> dict[str, Any]:
    data = {"item": ITEM, "task_class": "bug", **spec_fields()}
    return {**data, **overrides}


def test_fetch_writes_spec_prompt_and_signs(tmp_path: Path) -> None:
    seen: list[Any] = []
    out = tmp_path / "inputs"
    fetch(out, ENV, opener_for(payload(runtime_signs={9: True}), seen))
    request, timeout = seen[0]
    assert request.get_method() == "POST"
    assert json.loads(request.data) == {
        "item": ITEM,
        "stage": "implement",
        "nonce": NONCE,
    }
    assert timeout == 30
    assert (out / "spec.md").read_text() == SPEC
    prompt = (out / "prompt.md").read_text()
    assert prompt == build_prompt(SPEC)
    assert prompt.startswith(PROMPT_PREFACE) and prompt.endswith(SPEC)
    assert json.loads((out / "runtime-signs.json").read_text()) == {"9": True}


@pytest.mark.parametrize(
    ("env", "data", "code"),
    [
        ({**ENV, "FETCH_URL": "http://x.test/"}, payload(), "bad-fetch-url"),
        ({**ENV, "NONCE": "short"}, payload(), "bad-nonce"),
        ({**ENV, "ITEM": "../etc"}, payload(), "bad-item"),
        ({"ITEM": ITEM, "NONCE": NONCE}, payload(), "missing-env"),
        (ENV, payload(spec_sha256="0" * 64), "bad-payload"),
        (ENV, payload(item="W-1-2-3"), "bad-payload"),
        (ENV, payload(task_class="rewrite"), "bad-payload"),
    ],
)
def test_fetch_refusals(
    tmp_path: Path, env: dict[str, str], data: dict[str, Any], code: str
) -> None:
    with pytest.raises(JobError) as caught:
        fetch(tmp_path / "out", env, opener_for(data))
    assert caught.value.code == code
    assert not (tmp_path / "out" / "prompt.md").exists()


def test_fetch_network_error_is_a_job_error(tmp_path: Path) -> None:
    def broken(request: Any, timeout: float) -> Any:
        raise OSError("connection refused")

    with pytest.raises(JobError) as caught:
        fetch(tmp_path, ENV, broken)
    assert caught.value.code == "fetch-failed"


# --- CLI ---------------------------------------------------------------------


def test_cli_readiness_prints_json(
    repo: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    signs = tmp_path / "signs.json"
    signs.write_text(json.dumps({"9": True, "10": True, "11": True}))
    out = tmp_path / "readiness.json"
    code = main(
        [
            "readiness",
            "--repo",
            str(repo),
            "--signs",
            str(signs),
            "--out",
            str(out),
        ]
    )
    assert code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == json.loads(out.read_text())
    assert printed["level"] == 2


def test_cli_fetch_failure_exits_1(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = payload(spec_sha256="f" * 64)
    code = main(["fetch", "--out", str(tmp_path)], ENV, opener_for(bad))
    assert code == 1
    assert "bad-payload" in capsys.readouterr().err
