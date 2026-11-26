"""A small, local Amazon States Language interpreter (DESIGN §6 replay).

It walks the definition ``pipeline/asl.py`` builds, so a replay follows
the same states, choices and counters the deployed machine would. It
knows exactly what that definition uses, and refuses the rest:

- **Task**: ``Parameters`` (with ``.$`` paths, ``$$.Task.Token`` and
  ``States.MathAdd``), ``ResultSelector``, ``ResultPath`` (``null``
  discards the result), ``Catch``. A ``.waitForTaskToken`` resource
  gets a fresh token, and its result is the callback output itself;
  a plain Lambda's result sits under ``Payload`` as in Step Functions.
- **Choice**: ``StringEquals`` and ``NumericGreaterThanEquals`` on a
  ``Variable``, then ``Default``.
- **Pass**: ``InputPath``, ``Parameters`` or ``Result``, ``ResultPath``.
- **Wait**: ``Seconds`` or ``SecondsPath``. The sleep is never taken;
  the seconds are handed to ``on_wait`` (the replay's clock) and
  recorded on the visit.
- **Succeed** and **Fail** end the run.

Rules decided here (Step Functions behaviour, kept where it matters):

- ``ResultPath`` merges into the state's *raw* input, also when
  ``InputPath`` narrowed what the state saw (``ImplementStopped``).
- ``States.ALL`` catches every error except ``States.Runtime``, as in
  Step Functions; ``Retry`` is not replayed (it covers Lambda service
  errors, which a local call never raises).
- A path that names nothing is ``None`` in a Choice (so no rule
  matches) and a ``States.Runtime`` error anywhere else, which ends the
  replay loudly: the definition and the handlers disagree.
- ``max_steps`` (default 500) bounds a run, so a loop that the
  definition's counters fail to stop is an error, not a hang.
"""

from __future__ import annotations

import copy
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

WAIT_SUFFIX = ".waitForTaskToken"
MAX_STEPS = 500
_MATH_ADD = re.compile(r"^States\.MathAdd\((?P<path>[^,]+),\s*(?P<n>-?\d+)\)$")


class TaskFailed(Exception):
    """A task failed with an ASL error name (and a short cause)."""

    def __init__(self, error: str, cause: str = "") -> None:
        super().__init__(f"{error}: {cause}" if cause else error)
        self.error = error
        self.cause = cause


class RuntimeFault(Exception):
    """The definition asked for something this interpreter cannot do, or
    a path named nothing (Step Functions' ``States.Runtime``)."""


@dataclass(frozen=True)
class Visit:
    """One state entered, and what happened there."""

    name: str
    kind: str
    role: str | None = None
    stage: str | None = None
    outcome: str | None = None
    error: str | None = None
    seconds: int | None = None
    next: str | None = None


Invoke = Callable[[str, dict[str, Any], str | None], Any]
"""``(role, payload, task_token or None) -> result``. Raise
:class:`TaskFailed` for a task failure (a Lambda error, a job's
``SendTaskFailure``, a timeout)."""


@dataclass
class Interpreter:
    """Runs one execution of ``definition`` with ``invoke`` for tasks."""

    definition: Mapping[str, Any]
    roles: Mapping[str, str]  # FunctionName -> role
    invoke: Invoke
    on_visit: Callable[[Visit], None] = lambda visit: None
    on_wait: Callable[[int], None] = lambda seconds: None
    max_steps: int = MAX_STEPS
    visits: list[Visit] = field(default_factory=list)
    _tokens: int = 0

    def run(self, data: Any) -> Any:
        """Run from ``StartAt`` to an end state; return the final data."""
        states = self.definition["States"]
        name: str | None = self.definition["StartAt"]
        while name is not None:
            if len(self.visits) >= self.max_steps:
                raise RuntimeFault(f"more than {self.max_steps} states")
            state = states[name]
            kind = state["Type"]
            handler = getattr(self, f"_{kind.lower()}", None)
            if handler is None:
                raise RuntimeFault(f"{name}: unsupported type {kind}")
            visit, data, name = handler(name, state, data)
            self.visits.append(visit)
            self.on_visit(visit)
        return data

    # --- state types ------------------------------------------------------

    def _task(
        self, name: str, state: Mapping[str, Any], data: Any
    ) -> tuple[Visit, Any, str | None]:
        resource = str(state["Resource"])
        wait = resource.endswith(WAIT_SUFFIX)
        token = self._token() if wait else None
        context = {"Task": {"Token": token}}
        params = resolve(state.get("Parameters", {}), data, context)
        function = params.get("FunctionName")
        role = self.roles.get(str(function))
        if role is None:
            raise RuntimeFault(f"{name}: unknown function {function!r}")
        payload = params.get("Payload") or {}
        stage = payload.get("stage") if isinstance(payload, dict) else None
        try:
            raw = self.invoke(role, payload, token)
        except TaskFailed as failure:
            catcher = _catcher(state.get("Catch", []), failure.error)
            if catcher is None:
                raise
            error = {"Error": failure.error, "Cause": failure.cause}
            data = set_path(data, catcher.get("ResultPath", "$"), error)
            nxt = str(catcher["Next"])
            visit = Visit(
                name, "Task", role, stage, error=failure.error, next=nxt
            )
            return visit, data, nxt
        result = raw
        if not wait:
            result = {"Payload": raw}
            if "ResultSelector" in state:
                result = resolve(state["ResultSelector"], result, context)
        data = set_path(data, state.get("ResultPath", "$"), result)
        outcome = raw.get("outcome") if isinstance(raw, dict) else None
        nxt = _next(state)
        visit = Visit(
            name,
            "Task",
            role,
            stage,
            outcome=None if outcome is None else str(outcome),
            next=nxt,
        )
        return visit, data, nxt

    def _choice(
        self, name: str, state: Mapping[str, Any], data: Any
    ) -> tuple[Visit, Any, str | None]:
        for rule in state.get("Choices", []):
            if _matches(rule, data):
                nxt = str(rule["Next"])
                return Visit(name, "Choice", next=nxt), data, nxt
        if "Default" not in state:
            raise TaskFailed("States.NoChoiceMatched", name)
        nxt = str(state["Default"])
        return Visit(name, "Choice", next=nxt), data, nxt

    def _pass(
        self, name: str, state: Mapping[str, Any], data: Any
    ) -> tuple[Visit, Any, str | None]:
        seen = get_path(data, state.get("InputPath", "$"))
        if "Parameters" in state:
            result = resolve(state["Parameters"], seen, {})
        elif "Result" in state:
            result = copy.deepcopy(state["Result"])
        else:
            result = seen
        data = set_path(data, state.get("ResultPath", "$"), result)
        nxt = _next(state)
        shown = result if isinstance(result, str) else None
        return Visit(name, "Pass", outcome=shown, next=nxt), data, nxt

    def _wait(
        self, name: str, state: Mapping[str, Any], data: Any
    ) -> tuple[Visit, Any, str | None]:
        if "Seconds" in state:
            seconds = state["Seconds"]
        else:
            seconds = get_path(data, state["SecondsPath"])
        if isinstance(seconds, bool) or not isinstance(seconds, int):
            raise RuntimeFault(f"{name}: wait seconds {seconds!r}")
        self.on_wait(seconds)
        nxt = _next(state)
        return Visit(name, "Wait", seconds=seconds, next=nxt), data, nxt

    def _succeed(
        self, name: str, state: Mapping[str, Any], data: Any
    ) -> tuple[Visit, Any, str | None]:
        return Visit(name, "Succeed"), data, None

    def _fail(
        self, name: str, state: Mapping[str, Any], data: Any
    ) -> tuple[Visit, Any, str | None]:
        error = str(state.get("Error", "States.Fail"))
        return Visit(name, "Fail", error=error), data, None

    def _token(self) -> str:
        self._tokens += 1
        return f"replay-task-token-{self._tokens:04d}-" + "t" * 24


# --- paths -----------------------------------------------------------------


_MISSING = object()


def get_path(data: Any, path: str, context: Mapping[str, Any] | None = None):
    """The value at a simple JSONPath (``$``, ``$.a.b``, ``$$.Task.X``)."""
    if path == "$":
        return data
    if path.startswith("$$."):
        root: Any = context or {}
        parts = path[3:].split(".")
    elif path.startswith("$."):
        root = data
        parts = path[2:].split(".")
    else:
        raise RuntimeFault(f"not a path: {path!r}")
    value = root
    for part in parts:
        if not isinstance(value, Mapping) or part not in value:
            raise RuntimeFault(f"{path} names nothing")
        value = value[part]
    return value


def set_path(data: Any, path: str | None, value: Any) -> Any:
    """``data`` with ``value`` at ``path`` (``None`` keeps ``data``)."""
    if path is None:
        return data
    if path == "$":
        return copy.deepcopy(value)
    if not path.startswith("$."):
        raise RuntimeFault(f"not a result path: {path!r}")
    out = copy.deepcopy(data) if isinstance(data, Mapping) else {}
    node = out
    parts = path[2:].split(".")
    for part in parts[:-1]:
        child = node.get(part)
        if not isinstance(child, dict):
            child = {}
            node[part] = child
        node = child
    node[parts[-1]] = copy.deepcopy(value)
    return out


def resolve(
    template: Any, data: Any, context: Mapping[str, Any] | None
) -> Any:
    """``Parameters`` or ``ResultSelector`` filled in from ``data``."""
    if isinstance(template, Mapping):
        out: dict[str, Any] = {}
        for key, value in template.items():
            if key.endswith(".$"):
                out[key[:-2]] = _value(str(value), data, context)
            else:
                out[key] = resolve(value, data, context)
        return out
    if isinstance(template, list):
        return [resolve(v, data, context) for v in template]
    return copy.deepcopy(template)


def _value(expr: str, data: Any, context: Mapping[str, Any] | None) -> Any:
    match = _MATH_ADD.match(expr)
    if match:
        base = get_path(data, match["path"].strip(), context)
        if isinstance(base, bool) or not isinstance(base, int):
            raise RuntimeFault(f"{expr}: {base!r} is not an integer")
        return base + int(match["n"])
    if expr.startswith("States."):
        raise RuntimeFault(f"unsupported intrinsic: {expr}")
    return copy.deepcopy(get_path(data, expr, context))


def _matches(rule: Mapping[str, Any], data: Any) -> bool:
    try:
        value = get_path(data, str(rule["Variable"]))
    except RuntimeFault:
        value = _MISSING
    if "StringEquals" in rule:
        return isinstance(value, str) and value == rule["StringEquals"]
    if "NumericGreaterThanEquals" in rule:
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and value >= rule["NumericGreaterThanEquals"]
        )
    raise RuntimeFault(f"unsupported choice rule: {sorted(rule)}")


def _catcher(
    catchers: list[Mapping[str, Any]], error: str
) -> Mapping[str, Any] | None:
    for catcher in catchers:
        names = catcher.get("ErrorEquals", [])
        if error in names:
            return catcher
        if "States.ALL" in names and error != "States.Runtime":
            return catcher
    return None


def _next(state: Mapping[str, Any]) -> str | None:
    if state.get("End"):
        return None
    return str(state["Next"])
