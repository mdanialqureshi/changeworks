"""The Python that ``.github/workflows/changeworks.yml`` runs.

Each job step runs ``python -m changeworks.jobs.<prepare|verify|report>``
from a virtualenv in ``$RUNNER_TEMP`` that holds the factory's own code,
installed from a pinned commit; never from the target's workspace. This
module holds what the three share: the ``factory.toml`` model, the
payload the fetch function returns, a hardened ``git`` and the command
runner that tests replace.

Rules decided here where the design is silent:

* ``factory.toml`` lives at the repo root of the default branch (§2.2
  step 2) and is read from the base tree, never from a patch (it is a
  protected path). A missing file means the defaults below; an invalid
  one is an error. Per-class budgets may not exceed §2.6's caps:
  $0.25, 40 turns and 30 minutes per run, 2 CI rounds.
* The fetch function's contract: ``POST`` JSON ``{"item", "stage",
  "nonce"}`` over HTTPS; the reply is one JSON object
  (:class:`ImplementPayload`, :class:`VerifyPayload` or
  :class:`ThinkPayload`), at most 4 MiB. The implement run's ``prepare``
  job fetches the approved spec the same way verify fetches patch and
  holdouts, and a think run fetches its prompt and schema, so the
  dispatch inputs stay stage, item, task token and nonce.
* A payload's ``spec_sha256`` must equal ``spec_hash(spec)`` or the job
  stops before anything else runs.
* ``item`` must look like ``W-<repoId>-<issue>-<n>`` (§2.1) and the nonce
  like 16-128 URL-safe characters; anything else is refused before it is
  used in a path or a request.
* Every ``git`` call ignores system and global config, hooks and
  fsmonitor, and never prompts.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from changeworks.contract import TaskClass
from changeworks.untrusted import spec_hash

ITEM_RE = re.compile(r"W-[0-9]+-[0-9]+-[0-9]+")
NONCE_RE = re.compile(r"[A-Za-z0-9_-]{16,128}")
SHA_RE = re.compile(r"[0-9a-f]{40}")
FETCH_MAX_BYTES = 4 * 1024 * 1024
FETCH_TIMEOUT_S = 30

CAP_USD = 0.25
CAP_TURNS = 40
CAP_MINUTES = 30
CAP_CI_ROUNDS = 2


class JobError(Exception):
    """A job refused to go on. ``code`` is a short machine-readable tag."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


# --- factory.toml ------------------------------------------------------------


class _Strict(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class Budget(_Strict):
    """One class's per-run budget (§3), within §2.6's caps."""

    files: int = Field(ge=1)
    lines: int = Field(ge=1)
    turns: int = Field(ge=1, le=CAP_TURNS)
    tokens: int = Field(ge=1)
    minutes: int = Field(ge=1, le=CAP_MINUTES)
    usd: float = Field(ge=0, le=CAP_USD)
    ci_rounds: int = Field(default=CAP_CI_ROUNDS, ge=0, le=CAP_CI_ROUNDS)


class RepoMap(_Strict):
    """Where things are: the map, the check, the code and the tests."""

    map: str = "AGENTS.md"
    check_script: str = "scripts/check.sh"
    check_command: tuple[str, ...] = ("bash", "scripts/check.sh")
    code_dirs: tuple[str, ...] = ("src/",)
    tests_dir: str = "tests/"
    lockfile: str = "uv.lock"


DEFAULT_BUDGETS: dict[TaskClass, Budget] = {
    TaskClass.BUG: Budget(
        files=5, lines=200, turns=40, tokens=1_500_000, minutes=30, usd=0.25
    ),
    TaskClass.TEST: Budget(
        files=4, lines=300, turns=30, tokens=1_000_000, minutes=20, usd=0.15
    ),
    TaskClass.DOCS: Budget(
        files=5, lines=300, turns=20, tokens=600_000, minutes=15, usd=0.10
    ),
    TaskClass.LINT_TYPES: Budget(
        files=10, lines=200, turns=30, tokens=800_000, minutes=20, usd=0.15
    ),
    TaskClass.DEPS_FIX: Budget(
        files=3, lines=100, turns=30, tokens=1_000_000, minutes=20, usd=0.15
    ),
    TaskClass.SMALL_FEATURE: Budget(
        files=5, lines=400, turns=40, tokens=1_500_000, minutes=30, usd=0.25
    ),
}
"""Defaults for a repo whose ``factory.toml`` names no budget for a
class. ``templates/factory.toml`` repeats them so learners see them."""


class FactoryConfig(_Strict):
    """``factory.toml``: the repo's policy for the factory."""

    version: Literal[1] = 1
    repo: RepoMap = RepoMap()
    must_not_touch: tuple[str, ...] = ()
    budgets: dict[TaskClass, Budget] = Field(default_factory=dict)

    def budget(self, task_class: TaskClass) -> Budget:
        """The class's budget, or the default."""
        cls = TaskClass(task_class)
        return self.budgets.get(cls, DEFAULT_BUDGETS[cls])


def load_factory(repo: Path) -> FactoryConfig:
    """Read ``factory.toml`` from ``repo`` (defaults if absent)."""
    path = repo / "factory.toml"
    if not path.is_file():
        return FactoryConfig()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
        return FactoryConfig.model_validate(data)
    except (tomllib.TOMLDecodeError, ValueError) as exc:
        raise JobError("bad-factory-toml", f"factory.toml: {exc}") from exc


# --- payloads ---------------------------------------------------------------


class _Payload(_Strict):
    item: str
    task_class: TaskClass
    spec: str = Field(min_length=1)
    spec_sha256: str

    @model_validator(mode="after")
    def _checked(self) -> _Payload:
        if not ITEM_RE.fullmatch(self.item):
            raise ValueError(f"item {self.item!r} is not W-<repo>-<n>-<n>")
        if spec_hash(self.spec) != self.spec_sha256:
            raise ValueError("spec does not match spec_sha256")
        return self


class ImplementPayload(_Payload):
    """What ``prepare`` fetches for an implement run."""

    runtime_signs: dict[int, bool] = Field(default_factory=dict)


class VerifyPayload(_Payload):
    """What ``verify`` fetches: the patch, holdouts and their IDs.

    ``holdouts`` maps a relative ``*.py`` path to its text;
    ``holdout_ids`` are pytest IDs relative to the holdout directory
    (``test_x.py::test_y``) that must pass. ``flagged`` is the checker's
    file list, required for ``lint-types``.
    """

    base_sha: str
    patch: str
    holdouts: dict[str, str] = Field(default_factory=dict)
    holdout_ids: tuple[str, ...] = ()
    flagged: tuple[str, ...] | None = None

    @model_validator(mode="after")
    def _base(self) -> VerifyPayload:
        if not SHA_RE.fullmatch(self.base_sha):
            raise ValueError("base_sha is not a 40-hex commit")
        for path in self.holdouts:
            parts = path.split("/")
            if (
                not path.endswith(".py")
                or path.startswith("/")
                or "\\" in path
                or any(p in ("", ".", "..") for p in parts)
            ):
                raise ValueError(f"unsafe holdout path {path!r}")
        return self


THINK_PROMPT_MAX_CHARS = 200_000
THINK_SCHEMA_MAX_CHARS = 20_000


class ThinkPayload(_Strict):
    """What a think run fetches: a prompt and a JSON schema, nothing else.

    The prompt already holds the untrusted text inside
    :func:`~changeworks.untrusted.delimit` fences; ``schema`` is the JSON
    schema text the model's ``--json-schema`` output must fit.
    """

    item: str
    prompt: str = Field(min_length=1, max_length=THINK_PROMPT_MAX_CHARS)
    schema_: str = Field(
        alias="schema", min_length=2, max_length=THINK_SCHEMA_MAX_CHARS
    )

    @model_validator(mode="after")
    def _checked(self) -> ThinkPayload:
        if not ITEM_RE.fullmatch(self.item):
            raise ValueError(f"item {self.item!r} is not W-<repo>-<n>-<n>")
        try:
            schema = json.loads(self.schema_)
        except json.JSONDecodeError as exc:
            raise ValueError("schema is not JSON") from exc
        if not isinstance(schema, dict):
            raise ValueError("schema is not a JSON object")  # noqa: TRY004
        return self


class Opener(Protocol):
    """``urllib.request.urlopen``'s shape, with ``timeout`` by keyword.

    ``urlopen``'s second positional parameter is ``data``, not the
    timeout: passing the timeout positionally sends it as the body.
    """

    def __call__(
        self, request: urllib.request.Request, *, timeout: float
    ) -> Any: ...


def fetch_payload(
    url: str,
    *,
    item: str,
    stage: Literal["implement", "verify", "think"],
    nonce: str,
    opener: Opener | None = None,
) -> dict[str, Any]:
    """POST the single-use nonce to the fetch function; return its JSON.

    ``opener`` defaults to ``urllib.request.urlopen``; tests pass a fake.
    """
    if not url.startswith("https://"):
        raise JobError("bad-fetch-url", "the fetch URL must be https://")
    if not ITEM_RE.fullmatch(item):
        raise JobError("bad-item", f"item {item!r} is not W-<repo>-<n>-<n>")
    if not NONCE_RE.fullmatch(nonce):
        raise JobError("bad-nonce", "the nonce is not 16-128 URL-safe chars")
    body = json.dumps({"item": item, "stage": stage, "nonce": nonce})
    request = urllib.request.Request(
        url,
        data=body.encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    open_ = opener or urllib.request.urlopen
    try:
        with open_(request, timeout=FETCH_TIMEOUT_S) as response:
            raw = response.read(FETCH_MAX_BYTES + 1)
    except OSError as exc:  # URLError and HTTPError are OSErrors
        raise JobError("fetch-failed", f"fetch failed: {exc}") from exc
    if len(raw) > FETCH_MAX_BYTES:
        raise JobError("fetch-too-large", "fetch reply is over 4 MiB")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise JobError("fetch-not-json", "fetch reply is not JSON") from exc
    if not isinstance(data, dict):
        raise JobError("fetch-not-json", "fetch reply is not an object")
    return data


# --- running things ----------------------------------------------------------


@dataclass(frozen=True)
class RunResult:
    """A finished command: exit code and decoded output."""

    returncode: int
    stdout: str = ""
    stderr: str = ""


Runner = Callable[[Sequence[str]], RunResult]
"""Runs one argv and returns its result. Tests pass a fake."""


def subprocess_runner(argv: Sequence[str]) -> RunResult:
    """The real runner: no shell, output captured, never raises on exit."""
    done = subprocess.run(
        list(argv),
        capture_output=True,
        text=True,
        errors="replace",
        check=False,
    )
    return RunResult(done.returncode, done.stdout, done.stderr)


GIT_SAFE_CONFIG = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "core.untrackedCache=false",
)


def git_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """The environment for factory git calls: no system/global config."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith("GIT_") or k == "GIT_EXEC_PATH"
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
    )
    env.update(extra or {})
    return env


def git(
    repo: Path,
    *args: str,
    env: Mapping[str, str] | None = None,
    check: bool = True,
) -> bytes:
    """Run ``git -C repo <args>`` with hardened config; return stdout."""
    done = subprocess.run(
        ["git", *GIT_SAFE_CONFIG, "-C", str(repo), *args],
        capture_output=True,
        env=git_env(env),
        check=False,
    )
    if check and done.returncode != 0:
        message = done.stderr.decode("utf-8", "replace").strip()
        raise JobError("git-failed", f"git {args[0]}: {message}")
    return done.stdout


# --- output ------------------------------------------------------------------


def set_output(name: str, value: str) -> None:
    """Append ``name=value`` to ``$GITHUB_OUTPUT`` when it is set."""
    if "\n" in value or "\r" in value:
        raise ValueError("step outputs are single-line")
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


def write_json(path: Path, data: Any) -> None:
    """Write ``data`` as sorted, indented JSON (parents created)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def require_env(env: Mapping[str, str], name: str) -> str:
    """A non-empty environment value, or a JobError naming it."""
    value = env.get(name, "")
    if not value:
        raise JobError("missing-env", f"{name} is not set")
    return value
