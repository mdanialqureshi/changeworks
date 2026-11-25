"""Kill switch: the ``pause`` flag (DESIGN §2.1 Breaker, §2.6 row 5).

Checked before every model stage and every dispatch, and by ingress.
The flag lives in SSM Parameter Store; here it is read from any mapping
of parameter name to string value, so tests and SSM share one rule.

The rule fails closed: only ``false``, ``0``, ``off`` or ``no`` (any
case, surrounding spaces ignored) mean "running". A missing parameter, an
unreadable one, or any other value means paused, so deployment must
seed the parameter with ``false``.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Literal

PAUSE_KEY = "pause"
RUNNING_VALUES = frozenset({"false", "0", "off", "no"})


class KillSwitch:
    """Reads the ``pause`` flag from ``params[key]`` on every check."""

    def __init__(
        self, params: Mapping[str, str], key: str = PAUSE_KEY
    ) -> None:
        self._params = params
        self._key = key

    def is_paused(self) -> bool:
        try:
            value = self._params.get(self._key)
        except Exception:  # noqa: BLE001 - unreadable flag means paused
            return True
        if not isinstance(value, str):
            return True
        return value.strip().lower() not in RUNNING_VALUES

    def check_or_stop(self) -> Literal["paused"] | None:
        """``"paused"`` (the run stop) if paused, else None."""
        return "paused" if self.is_paused() else None
