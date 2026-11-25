"""``AnthropicModel``: the harness's ``Model`` on the Claude API (DESIGN §4).

The harness engine's provider: Haiku 5.5 on the Claude Messages API with
an API key on prepaid credits (§2.5, §2.6 row 1b). Standard library only
(``urllib.request``); the HTTP transport is injectable, so tests replay
recorded responses and never touch the network.

Rules from the design:

- **API key only, never a plan token** (§4 "Plan terms": the factory's
  own code never calls the API with a plan token). A key that looks like
  a ``claude setup-token`` OAuth token (``sk-ant-oat``) is refused. The
  key comes in as an argument (the caller reads SSM); it is sent only in
  the ``x-api-key`` header and never appears in ``repr``, errors or logs.
- **Errors map through** ``errors.map_provider_error`` (§2.2 step 6,
  [MN-4]): 429 and plan limits are ``throttled`` (with ``reset_at`` from
  ``errors.reset_at``), the 400 self-set spend limit is
  ``budget_exceeded``, a too-low credit balance is ``monthly_budget``.
  :class:`ProviderError` carries the stop, the reset time, the HTTP
  status and the API's error type.
- **The 100K guard** (§2.5): Haiku 5.5 charges 5x above 100K prompt
  tokens, so a request whose estimated prompt passes
  ``max_prompt_tokens`` (default 80K, at 4 characters a token, the
  harness's own estimate) is refused before it is sent
  (:class:`PromptTooLarge`), and the harness compacts first.
- ``max_tokens`` 8192; default model ``claude-haiku-5-5``.
- **Usage**: ``input_tokens`` excludes cache reads and writes, as the API
  reports; they go to ``cache_read_tokens`` and ``cache_write_tokens``.

Rules decided here (DESIGN is silent):

- **Retries**: 429 is never retried here (the state machine waits for
  the reset and reruns from base, §2.2 step 6). 500, 502, 503, 504 and
  529 are retried up to ``max_retries`` (default 2) with the
  ``retry-after`` delay, else 2**attempt seconds; then they raise
  ``failed``. The sleep is injectable.
- **Prompt caching**: requests carry top-level
  ``cache_control: {"type": "ephemeral"}`` (§2.5 assumes ~90% cacheable).
- **Thinking blocks are passed back unchanged.** The harness's ``Turn``
  keeps only text and calls, so the model remembers each tool-calling
  reply's raw content blocks by its first call id and sends them back
  verbatim when that turn is replayed (tool use with thinking needs the
  thinking block returned).
- **Message shape**: harness ``tool`` messages become ``tool_result``
  blocks (``is_error`` when the tool failed); consecutive user-side
  messages are merged into one ``user`` message, results first.
- A ``refusal`` stop raises ``failed`` with error code ``refusal``.
- Requests whose real prompt (input + cache read + cache write) passed
  100K tokens are counted in ``long_context_turns`` so the surcharge,
  which ``list_usd`` does not model, is visible.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from changeworks.core.harness.model import Call, Request, Turn
from changeworks.errors import Stop, map_provider_error, reset_at
from changeworks.state.runs import Usage

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
DEFAULT_MODEL = "claude-haiku-5-5"
MAX_TOKENS = 8192
MAX_PROMPT_TOKENS = 80_000
LONG_CONTEXT_TOKENS = 100_000
CHARS_PER_TOKEN = 4
RETRY_STATUSES = frozenset({500, 502, 503, 504, 529})
PLAN_TOKEN_PREFIX = "sk-ant-oat"


@dataclass(frozen=True)
class Response:
    """One HTTP response: status, headers (lower-case keys) and body."""

    status: int
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""


Transport = Callable[[str, Mapping[str, str], bytes, float], Response]


class ProviderError(Exception):
    """A provider call failed; ``stop`` is the run stop it maps to."""

    def __init__(
        self,
        message: str,
        *,
        stop: Stop,
        status: int = 0,
        code: str = "",
        reset: datetime | None = None,
    ) -> None:
        super().__init__(message)
        self.stop: Stop = stop
        self.status = status
        self.code = code
        self.reset_at = reset


class PromptTooLarge(ProviderError):
    """The estimated prompt is over the guard: compact before sending."""

    def __init__(self, estimated: int, limit: int) -> None:
        super().__init__(
            f"estimated prompt of {estimated} tokens is over the "
            f"{limit}-token guard; compact the context first",
            stop="failed",
            code="prompt_too_large",
        )
        self.estimated = estimated
        self.limit = limit


def urllib_transport(
    url: str, headers: Mapping[str, str], body: bytes, timeout: float
) -> Response:
    """POST with ``urllib.request``. Never called in tests."""
    request = urllib.request.Request(
        url, data=body, headers=dict(headers), method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as reply:
            return Response(reply.status, _lower(reply.headers), reply.read())
    except urllib.error.HTTPError as err:
        return Response(err.code, _lower(err.headers), err.read())
    except (urllib.error.URLError, TimeoutError) as err:
        reason = type(getattr(err, "reason", err)).__name__
        raise ProviderError(
            f"could not reach the Claude API: {reason}",
            stop="failed",
            code="connection_error",
        ) from None


def estimate_prompt_tokens(payload: Mapping[str, Any]) -> int:
    """About four characters a token over system, tools and messages."""
    parts = (payload.get("system", ""), payload.get("tools", []))
    text = json.dumps(parts) + json.dumps(payload.get("messages", []))
    return len(text) // CHARS_PER_TOKEN


class AnthropicModel:
    """The core harness ``Model`` protocol against the Messages API."""

    def __init__(
        self,
        api_key: str,
        *,
        model: str = DEFAULT_MODEL,
        max_tokens: int = MAX_TOKENS,
        max_prompt_tokens: int = MAX_PROMPT_TOKENS,
        transport: Transport = urllib_transport,
        url: str = API_URL,
        timeout: float = 600.0,
        max_retries: int = 2,
        cache: bool = True,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        if not api_key or not api_key.strip():
            raise ValueError("an API key is required")
        if api_key.startswith(PLAN_TOKEN_PREFIX):
            raise ValueError(
                "that is a plan (OAuth) token; the harness is API-key only"
            )
        self._api_key = api_key
        self.model = model
        self.max_tokens = max_tokens
        self.max_prompt_tokens = max_prompt_tokens
        self.transport = transport
        self.url = url
        self.timeout = timeout
        self.max_retries = max_retries
        self.cache = cache
        self.sleep = sleep
        self.clock = clock
        self.usage = Usage()
        self.last_usage = Usage()
        self.requests = 0
        self.long_context_turns = 0
        self._raw: dict[str, list[dict]] = {}

    def __repr__(self) -> str:
        return f"AnthropicModel(model={self.model!r})"

    def payload(self, request: Request) -> dict[str, Any]:
        """The Messages API request body for one harness Request."""
        body: dict[str, Any] = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "system": request.system,
            "tools": [_tool(spec) for spec in request.tools],
            "messages": self._messages(request.messages),
        }
        if self.cache:
            body["cache_control"] = {"type": "ephemeral"}
        return body

    def complete(self, request: Request) -> Turn:
        body = self.payload(request)
        estimated = estimate_prompt_tokens(body)
        if estimated > self.max_prompt_tokens:
            raise PromptTooLarge(estimated, self.max_prompt_tokens)
        data = json.dumps(body).encode("utf-8")
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": API_VERSION,
            "content-type": "application/json",
        }
        attempt = 0
        while True:
            self.requests += 1
            response = self.transport(self.url, headers, data, self.timeout)
            if response.status == 200:
                return self._turn(_json(response.body))
            retry = (
                response.status in RETRY_STATUSES
                and attempt < self.max_retries
            )
            if not retry:
                raise self._error(response)
            self.sleep(_delay(response.headers, attempt))
            attempt += 1

    # --- conversions -------------------------------------------------------

    def _messages(self, messages: list[dict]) -> list[dict]:
        out: list[dict] = []
        for message in messages:
            role = message["role"]
            if role == "assistant":
                out.append(
                    {"role": "assistant", "content": self._assistant(message)}
                )
                continue
            if role == "tool":
                block = {
                    "type": "tool_result",
                    "tool_use_id": message["call_id"],
                    "content": str(message["content"]),
                }
                if not message.get("ok", True):
                    block["is_error"] = True
            else:
                block = {"type": "text", "text": str(message["content"])}
            if out and out[-1]["role"] == "user":
                out[-1]["content"].append(block)
            else:
                out.append({"role": "user", "content": [block]})
        return out

    def _assistant(self, message: dict) -> list[dict]:
        calls = message.get("calls") or []
        if calls and calls[0]["id"] in self._raw:
            return self._raw[calls[0]["id"]]
        blocks: list[dict] = []
        if message.get("content"):
            blocks.append({"type": "text", "text": message["content"]})
        for call in calls:
            blocks.append(
                {
                    "type": "tool_use",
                    "id": call["id"],
                    "name": call["name"],
                    "input": call["args"],
                }
            )
        return blocks or [{"type": "text", "text": "(no reply)"}]

    def _turn(self, body: Any) -> Turn:
        if not isinstance(body, dict):
            raise ProviderError(
                "the API returned a body that is not a message",
                stop="failed",
                code="bad_response",
            )
        self._count(body.get("usage") or {})
        if body.get("stop_reason") == "refusal":
            raise ProviderError(
                "the model declined the request",
                stop="failed",
                code="refusal",
            )
        content = body.get("content") or []
        texts, calls = [], []
        for block in content:
            kind = block.get("type")
            if kind == "text":
                texts.append(block.get("text", ""))
            elif kind == "tool_use":
                args = block.get("input")
                calls.append(
                    Call(
                        id=block["id"],
                        name=block["name"],
                        args=args if isinstance(args, dict) else {},
                    )
                )
        if calls:
            self._raw[calls[0].id] = content
        return Turn(text="\n".join(t for t in texts if t), calls=calls)

    def _count(self, raw: Mapping[str, Any]) -> None:
        used = Usage(
            input_tokens=int(raw.get("input_tokens", 0) or 0),
            output_tokens=int(raw.get("output_tokens", 0) or 0),
            cache_read_tokens=int(raw.get("cache_read_input_tokens", 0) or 0),
            cache_write_tokens=int(
                raw.get("cache_creation_input_tokens", 0) or 0
            ),
        )
        self.last_usage = used
        self.usage = Usage(
            input_tokens=self.usage.input_tokens + used.input_tokens,
            output_tokens=self.usage.output_tokens + used.output_tokens,
            cache_read_tokens=self.usage.cache_read_tokens
            + used.cache_read_tokens,
            cache_write_tokens=self.usage.cache_write_tokens
            + used.cache_write_tokens,
        )
        prompt = (
            used.input_tokens
            + used.cache_read_tokens
            + used.cache_write_tokens
        )
        if prompt > LONG_CONTEXT_TOKENS:
            self.long_context_turns += 1

    def _error(self, response: Response) -> ProviderError:
        body = _json(response.body)
        if body is None:
            body = response.body.decode("utf-8", errors="replace")
        stop = map_provider_error(response.status, body)
        error = body.get("error") if isinstance(body, dict) else None
        error = error if isinstance(error, dict) else {}
        code = str(error.get("type") or f"http_{response.status}")
        said = str(error.get("message") or "")[:300]
        reset = None
        if stop == "throttled":
            reset = reset_at(response.headers, body, now=self.clock())
        message = f"HTTP {response.status} {code}: {said}".rstrip(": ")
        return ProviderError(
            message,
            stop=stop,
            status=response.status,
            code=code,
            reset=reset,
        )


def _tool(spec: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "name": spec["name"],
        "description": spec.get("description") or spec["name"],
        "input_schema": spec.get("parameters")
        or {"type": "object", "properties": {}},
    }


def _json(raw: bytes) -> Any:
    try:
        return json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError, json.JSONDecodeError:
        return None


def _lower(headers: Any) -> dict[str, str]:
    return {str(k).lower(): str(v) for k, v in dict(headers or {}).items()}


def _delay(headers: Mapping[str, str], attempt: int) -> float:
    value = {k.lower(): v for k, v in headers.items()}.get("retry-after")
    if value is not None and value.strip().isdigit():
        return float(int(value.strip()))
    return float(2**attempt)
