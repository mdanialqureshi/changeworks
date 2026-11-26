"""What every Lambda handler shares (DESIGN §2.1, §2.4, §2.6, §2.7).

- **Environment.** :func:`require` reads a variable the stack sets
  (``TABLE``, ``PARAMS``, ``STATE_MACHINE``) and fails closed: a missing
  or empty value is :class:`ConfigError`, never a default.
- **Clients** are boto3 clients built on first use and reused while the
  Lambda container lives (:func:`client`).
- **Parameters.** :class:`Params` reads plain SSM parameters under
  ``PARAMS`` (``pause``, ``caps``, ``approvers``, ``models``) through a
  cache with a short TTL (10 s), so a busy function does not hammer SSM
  and a changed ``pause`` takes effect within seconds. It is the mapping
  :class:`~changeworks.state.killswitch.KillSwitch` reads; a read that
  fails raises, and the kill switch treats that as paused.
- **Secrets.** :class:`Secrets` reads ``<PARAMS>/secret/<name>``
  SecureStrings, and only the names :data:`SECRET_READERS` grants the
  role (the same table as ``infra/stack.py``; a test keeps them equal).
  A secret value is never logged, returned or put in an error: errors
  name the parameter only.
- **The GitHub client** (:func:`github`) is built from the ``app-key``
  secret and the item's keys. The secret is JSON ``{"app_id": ...,
  "private_key": "<PEM>"}``; the installation and repository come from
  the item (ingress copies them from the webhook), and
  :class:`~changeworks.github.client.AppAuth` narrows every token to
  that one repository and the call's scope.
- **Metrics** are CloudWatch EMF lines on stdout, namespace
  ``Changeworks``, no dimensions (§2.7): :func:`emit`.
- **Table values** written from a callback or a model go through
  :func:`dynamo_safe` (floats become Decimals; DynamoDB refuses floats),
  and every handler result through :func:`plain` (Decimals become ints
  or strings, so the Lambda runtime can serialise it).

Rules decided here (the design is silent):

- **Think output is keyed** ``RUN#<execution>`` / ``TRIAGE#<asked>`` or
  ``DRAFT#<drafts>`` (:func:`think_sk`). The stage stores its prompt and
  schema there when it needs the model (:class:`NeedModel`); ``store``
  adds ``raw``; the stage runs again and reads it. A decided stage keeps
  its result there too (``decided``), so a retried Lambda returns the
  same decision instead of deciding twice.
- **Nonces are stored as hashes.** ``HOLDOUT#<execution>`` /
  ``NONCE#<sha256(nonce)>``; the job sends the nonce, the holdout
  function hashes it. A reader of the table cannot replay one.
- **Task tokens of the human gates** are stored as they are (they must
  be sent back to Step Functions) with their SHA-256 beside them; run
  tokens (implement, verify, think) are never stored, only hashed into
  the dispatch marker.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from changeworks.stages import ModelCall, get_fields, update
from changeworks.state.killswitch import KillSwitch
from changeworks.state.table import TableLike

PARAM_TTL_S = 10.0
SECRET_TTL_S = 300.0
NAMESPACE = "Changeworks"
WORKFLOW = "changeworks.yml"

#: Which functions may read which secret (§2.4 "Credentials"). Kept equal
#: to ``infra.stack.SECRET_READERS`` by a test; the stack module imports
#: aws_cdk, which the Lambda bundle does not carry.
SECRET_READERS: dict[str, tuple[str, ...]] = {
    "ingress": ("webhook-secret", "app-key"),  # reads sender permission
    "intake": ("app-key",),
    "spec": ("app-key",),
    "gate": ("app-key",),
    "dispatch": ("app-key", "api-key"),
    "publish": ("app-key",),
    "merge": ("app-key",),
    "record": ("app-key",),  # mirrors the final labels
    "monitor": ("app-key",),
}

#: The ten metrics of §2.7, by EMF name and unit, then the two that only
#: the escape monitor emits for its alarms (``ApprovalsWaiting``: human
#: gates waiting more than 3 days; ``AutonomyRevoked``: repos that lost
#: earned auto-merge). Those two are sent only when non-zero, so they use
#: a few metric-hours a month (custom metrics bill by the hour).
METRICS: dict[str, str] = {
    "RunsStarted": "Count",
    "Merged": "Count",
    "NeedsHuman": "Count",
    "Failed": "Count",
    "Throttled": "Count",
    "ListCostUsd": "None",
    "OutputTokens": "Count",
    "CacheReadRatio": "None",
    "JobMinutes": "None",
    "VerifyFailures": "Count",
    "ApprovalsWaiting": "Count",
    "AutonomyRevoked": "Count",
}


class ConfigError(RuntimeError):
    """The function's environment or configuration is incomplete."""


class SecretRefused(PermissionError):
    """This role may not read that secret (§2.4)."""


class NeedModel(Exception):
    """A model stage has no stored output yet: answer ``think``."""


# --- environment and clients -------------------------------------------------


def require(name: str, environ: Mapping[str, str] | None = None) -> str:
    """A non-empty environment variable, or ConfigError (fail closed)."""
    value = (os.environ if environ is None else environ).get(name, "")
    if not value:
        raise ConfigError(f"{name} is not set")
    return value


_clients: dict[str, Any] = {}


def client(service: str) -> Any:
    """A boto3 client, built on first use and reused."""
    if service not in _clients:
        import boto3

        _clients[service] = boto3.client(service)
    return _clients[service]


def table() -> TableLike:
    """The factory's DynamoDB table (``TABLE``)."""
    from changeworks.state.dynamo import DynamoTable

    return DynamoTable(require("TABLE"), client("dynamodb"))


# --- parameters and secrets --------------------------------------------------


Clock = Callable[[], float]


@dataclass
class Params:
    """Plain SSM parameters under ``prefix``, cached for ``ttl`` seconds.

    ``get(name)`` returns the value or None if the parameter does not
    exist; any other failure raises (the kill switch reads that as
    paused).
    """

    ssm: Any
    prefix: str
    ttl: float = PARAM_TTL_S
    clock: Clock = time.monotonic
    _cache: dict[str, tuple[float, str | None]] = field(default_factory=dict)

    def get(self, name: str, default: str | None = None) -> str | None:
        now = self.clock()
        hit = self._cache.get(name)
        if hit is not None and now - hit[0] < self.ttl:
            value = hit[1]
        else:
            value = _read_parameter(self.ssm, f"{self.prefix}/{name}", False)
            self._cache[name] = (now, value)
        return default if value is None else value

    def json(self, name: str, default: Any) -> Any:
        """The parameter as JSON (floats as Decimal), or ``default``."""
        raw = self.get(name)
        if raw is None:
            return default
        try:
            return json.loads(raw, parse_float=Decimal)
        except json.JSONDecodeError as exc:
            raise ConfigError(f"{self.prefix}/{name} is not JSON") from exc

    def approvers(self) -> list[str]:
        """The approver allowlist (``approvers``, a JSON list of logins)."""
        value = self.json("approvers", [])
        if not isinstance(value, list) or not all(
            isinstance(v, str) for v in value
        ):
            raise ConfigError("approvers must be a JSON list of logins")
        return [v.strip() for v in value if v.strip()]

    def models(self) -> dict[str, Any]:
        """``models``: ``default`` model, optional ``route``, ``prices``."""
        value = self.json("models", {})
        if not isinstance(value, dict):
            raise ConfigError("models must be a JSON object")
        return value


def killswitch(params: Params | Mapping[str, str]) -> KillSwitch:
    return KillSwitch(params)  # type: ignore[arg-type]


@dataclass
class Secrets:
    """SecureStrings under ``<prefix>/secret``, only those ``role`` may read."""

    ssm: Any
    prefix: str
    role: str
    ttl: float = SECRET_TTL_S
    clock: Clock = time.monotonic
    _cache: dict[str, tuple[float, str | None]] = field(
        default_factory=dict, repr=False
    )

    def __repr__(self) -> str:
        return f"Secrets(role={self.role!r})"

    def optional(self, name: str) -> str | None:
        """The secret, or None if it was never written."""
        if name not in SECRET_READERS.get(self.role, ()):
            raise SecretRefused(f"{self.role} may not read secret {name!r}")
        now = self.clock()
        hit = self._cache.get(name)
        if hit is not None and now - hit[0] < self.ttl:
            return hit[1]
        value = _read_parameter(self.ssm, f"{self.prefix}/secret/{name}", True)
        self._cache[name] = (now, value)
        return value

    def get(self, name: str) -> str:
        value = self.optional(name)
        if not value:
            raise ConfigError(f"secret {name!r} is not set")
        return value


def _read_parameter(ssm: Any, name: str, decrypt: bool) -> str | None:
    try:
        reply = ssm.get_parameter(Name=name, WithDecryption=decrypt)
    except ssm.exceptions.ParameterNotFound:
        return None
    except Exception as exc:  # noqa: BLE001 - never echo the reply
        raise ConfigError(
            f"could not read {name}: {type(exc).__name__}"
        ) from None
    return str(reply["Parameter"]["Value"])


def params() -> Params:
    return Params(client("ssm"), require("PARAMS"))


def secrets(role: str) -> Secrets:
    return Secrets(client("ssm"), require("PARAMS"), role)


# --- GitHub --------------------------------------------------------------------


def app_credentials(secret: str) -> tuple[str, bytes]:
    """``(app_id, private key PEM)`` from the ``app-key`` secret."""
    try:
        data = json.loads(secret)
    except json.JSONDecodeError:
        data = None
    if (
        not isinstance(data, dict)
        or not str(data.get("app_id", "")).strip()
        or not isinstance(data.get("private_key"), str)
    ):
        raise ConfigError(
            'app-key must be JSON {"app_id": ..., "private_key": "<PEM>"}'
        )
    return str(data["app_id"]).strip(), data["private_key"].encode("ascii")


def github(
    item: Mapping[str, Any],
    secrets: Secrets,
    *,
    transport: Any = None,
) -> Any:
    """A GitHub client for the item's repository, as the App."""
    from changeworks.github.client import (
        AppAuth,
        GitHubClient,
        urllib_transport,
    )

    repo = item.get("repo")
    installation = item.get("installation")
    repo_id = item.get("repo_id")
    if not isinstance(repo, str) or not _positive(installation):
        raise ConfigError("the item has no repo or installation")
    if not _positive(repo_id):
        raise ConfigError("the item has no repo_id")
    app_id, key = app_credentials(secrets.get("app-key"))
    send = transport or urllib_transport()
    auth = AppAuth(
        app_id=app_id,
        private_key_pem=key,
        installation_id=int(installation),
        repository_id=int(repo_id),
        transport=send,
    )
    return GitHubClient(repo, auth, send)


def _positive(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


# --- table helpers -------------------------------------------------------------


THINK_SK = {"triage": ("TRIAGE", "asked"), "draft": ("DRAFT", "drafts")}


def think_sk(stage: str, event: Mapping[str, Any]) -> str:
    """``TRIAGE#<asked>`` or ``DRAFT#<drafts>`` for a model stage."""
    prefix, counter = THINK_SK[stage]
    value = event.get(counter)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{counter} must be an int >= 0: {value!r}")
    return f"{prefix}#{value}"


def stored_model(
    table: TableLike, run: str, sk: str, now: Callable[[], datetime]
) -> ModelCall:
    """A ModelCall that answers from ``store``'s raw output, if any.

    Without one, it stores the prompt and schema for the think run and
    raises :class:`NeedModel`.
    """

    def call(prompt: str, schema: str) -> str:
        fields = get_fields(table, run, sk)
        raw = fields.get("raw")
        if isinstance(raw, str) and raw:
            return raw
        update(
            table,
            run,
            sk,
            prompt=prompt,
            schema=schema,
            prompt_sha256=sha256(prompt),
            asked_at=iso_now(now),
        )
        raise NeedModel

    return call


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def iso_now(now: Callable[[], datetime]) -> str:
    from changeworks.stages import iso

    return iso(now())


def utc_now() -> datetime:
    return datetime.now(UTC)


def dynamo_safe(value: Any) -> Any:
    """``value`` with every float as a Decimal (DynamoDB has no floats)."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        return Decimal(repr(value))
    if isinstance(value, Mapping):
        return {str(k): dynamo_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [dynamo_safe(v) for v in value]
    return value


def plain(value: Any) -> Any:
    """``value`` with every Decimal as an int (if whole) or a string."""
    if isinstance(value, Decimal):
        return int(value) if value == value.to_integral_value() else str(value)
    if isinstance(value, Mapping):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    return value


# --- output ----------------------------------------------------------------------


def emit(
    values: Mapping[str, float | int | Decimal],
    *,
    out: Callable[[str], Any] | None = None,
    now: Callable[[], float] = time.time,
) -> str | None:
    """Print one EMF line for ``values`` (names from :data:`METRICS`)."""
    known = {k: v for k, v in values.items() if k in METRICS}
    unknown = set(values) - set(known)
    if unknown:
        raise ValueError(f"unknown metrics: {sorted(unknown)}")
    if not known:
        return None
    line = json.dumps(
        {
            "_aws": {
                "Timestamp": int(now() * 1000),
                "CloudWatchMetrics": [
                    {
                        "Namespace": NAMESPACE,
                        "Dimensions": [[]],
                        "Metrics": [
                            {"Name": name, "Unit": METRICS[name]}
                            for name in known
                        ],
                    }
                ],
            },
            **{name: float(value) for name, value in known.items()},
        },
        sort_keys=True,
    )
    (out or _print)(line)
    return line


def log(event: str, **fields: Any) -> None:
    """One JSON log line. Callers pass keys and outcomes only."""
    _print(json.dumps({"event": event, **plain(fields)}, sort_keys=True))


def _print(line: str) -> None:
    print(line, file=sys.stdout, flush=True)


def stage_keys(event: Mapping[str, Any]) -> dict[str, Any]:
    """The keys a stage logs: never a body, patch, token or callback."""
    item = event.get("item") or {}
    return {
        "stage": event.get("stage"),
        "execution": item.get("execution") if isinstance(item, dict) else None,
        "round": event.get("round"),
        "attempt": event.get("attempt"),
    }
