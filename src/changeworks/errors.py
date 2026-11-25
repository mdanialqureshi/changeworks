"""Map model-provider errors to run stops (DESIGN §2.2 step 6, [MN-4]).

| Status | Text contains (case-insensitive) | Stop                |
|--------|----------------------------------|---------------------|
| 429    | anything                         | ``throttled``       |
| any    | ``credit balance is too low``    | ``monthly_budget``  |
| 400    | ``specified api usage limit``    | ``budget_exceeded`` |
| 400    | ``spend limit``                  | ``budget_exceeded`` |
| any    | ``usage limit``                  | ``throttled``       |
| any    | ``limit reached``                | ``throttled``       |
| any    | ``hit your limit``               | ``throttled``       |
| any    | ``rate_limit_error``             | ``throttled``       |
| any    | ``rate limit``                   | ``throttled``       |
| other  |                                  | ``failed``          |

Rules are tried top to bottom; the first match wins, so the spend-limit
rows (whose wording also says "usage limits") come before the plan-limit
rows. Real provider messages vary, so the rules are data (``RULES``) and
each has a test; add a row rather than a branch. ``status`` 0 means no
HTTP status (for example a message parsed from ``claude -p`` output).

``reset_at`` finds when a throttle ends, in this order: a
``retry-after`` header (seconds or HTTP date); the latest
``anthropic-ratelimit-*-reset`` header (RFC 3339 or epoch seconds); a
reset time in the body (``...|<epoch>`` as Claude Code prints it, or an
ISO-style date and time, read as UTC when no offset is given). The latest
header reset is used because waiting too long costs a little time and
waiting too little costs a whole rerun. Relative wording ("resets 3pm")
is not parsed: the caller falls back to its default wait.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Literal

Stop = Literal["throttled", "budget_exceeded", "monthly_budget", "failed"]

ANY_STATUS = None

RULES: tuple[tuple[int | None, str, Stop], ...] = (
    (429, "", "throttled"),
    (ANY_STATUS, "credit balance is too low", "monthly_budget"),
    (400, "specified api usage limit", "budget_exceeded"),
    (400, "spend limit", "budget_exceeded"),
    (ANY_STATUS, "usage limit", "throttled"),
    (ANY_STATUS, "limit reached", "throttled"),
    (ANY_STATUS, "hit your limit", "throttled"),
    (ANY_STATUS, "rate_limit_error", "throttled"),
    (ANY_STATUS, "rate limit", "throttled"),
)

RESET_HEADER_RE = re.compile(r"anthropic-ratelimit-[a-z-]*reset")
_EPOCH_RE = re.compile(r"\|\s*(\d{9,11})\b")
_DATETIME_RE = re.compile(
    r"(\d{4}-\d{2}-\d{2})(?:[T ]|\s+at\s+)(\d{2}:\d{2}(?::\d{2})?)"
    r"(?:\.\d+)?\s*(Z|UTC|[+-]\d{2}:?\d{2})?",
    re.IGNORECASE,
)


def map_provider_error(status: int, body: Mapping | str | None) -> Stop:
    """The run stop for one provider error response."""
    text = _text(body).lower()
    for rule_status, needle, stop in RULES:
        if rule_status is not ANY_STATUS and rule_status != status:
            continue
        if needle in text:
            return stop
    return "failed"


def reset_at(
    headers: Mapping[str, str] | None = None,
    body: Mapping | str | None = None,
    *,
    now: datetime | None = None,
) -> datetime | None:
    """When the limit resets (aware UTC), or None if nothing says."""
    now = now or datetime.now(UTC)
    lower = {str(k).lower(): str(v) for k, v in (headers or {}).items()}
    retry = lower.get("retry-after")
    if retry is not None:
        found = _retry_after(retry.strip(), now)
        if found is not None:
            return found
    resets = [
        parsed
        for key, value in lower.items()
        if RESET_HEADER_RE.fullmatch(key)
        and (parsed := _timestamp(value.strip())) is not None
    ]
    if resets:
        return max(resets)
    return _reset_in_text(_text(body))


def _text(body: Mapping | str | None) -> str:
    if body is None:
        return ""
    if isinstance(body, str):
        return body
    return json.dumps(body, ensure_ascii=False, default=str)


def _retry_after(value: str, now: datetime) -> datetime | None:
    if value.isdigit():
        return now + timedelta(seconds=int(value))
    try:
        parsed = parsedate_to_datetime(value)
    except TypeError, ValueError, IndexError:
        return None
    return _aware(parsed)


def _timestamp(value: str) -> datetime | None:
    if value.isdigit():
        return datetime.fromtimestamp(int(value), UTC)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return _aware(parsed)


def _reset_in_text(text: str) -> datetime | None:
    epoch = _EPOCH_RE.search(text)
    if epoch:
        return datetime.fromtimestamp(int(epoch.group(1)), UTC)
    match = _DATETIME_RE.search(text)
    if not match:
        return None
    day, clock, zone = match.groups()
    zone = (zone or "+00:00").upper()
    if zone in ("Z", "UTC"):
        zone = "+00:00"
    try:
        return _aware(datetime.fromisoformat(f"{day}T{clock}{zone}"))
    except ValueError:
        return None


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
