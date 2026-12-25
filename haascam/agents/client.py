"""Claude API access: availability, one `run_task` that routes, calls, escalates and falls back,
and the execution log rows (DESIGN.md sections 1.4 and 7).

No key is ever read, stored or logged here: `anthropic.AsyncAnthropic()` resolves credentials.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Generic, TypeVar

import anthropic
import pydantic

from ..models import AgentTask
from .prompts import user_message
from .router import Tier, route

logger = logging.getLogger(__name__)

SchemaT = TypeVar("SchemaT", bound=pydantic.BaseModel)

DEFAULT_MODELS: dict[Tier, str] = {"sonnet": "claude-sonnet-5-6", "haiku": "claude-haiku-5-5"}
DEFAULT_EFFORT: dict[Tier, str] = {"sonnet": "medium", "haiku": "low"}
MAX_TOKENS: dict[Tier, int] = {"sonnet": 16000, "haiku": 4000}
TIMEOUT: dict[Tier, float] = {"sonnet": 180.0, "haiku": 30.0}
MAX_RETRIES = 1  # the SDK's own retries; the default of 2 lets one stalled call take far too long
PRICES: dict[Tier, tuple[float, float]] = {"sonnet": (2.00, 10.00), "haiku": (0.10, 0.50)}  # $/M in, out
CACHE_WRITE = 1.25  # multiple of the input price
CACHE_READ: dict[Tier, float] = {"sonnet": 0.05, "haiku": 0.10}  # multiples of the input price
# A request whose whole prompt is longer than this is billed at the higher prices.
LONG_PROMPT: dict[Tier, tuple[int, float, float]] = {"haiku": (100_000, 0.50, 2.50)}  # tokens, $/M in, out
FALLBACK_BETA = "server-side-fallback-2026-07-01"
AVAILABILITY_TTL = 60.0
SIGN_IN_HINT = "Run `ant auth login` or set ANTHROPIC_API_KEY, then restart the app."
NO_CREDITS = (
    "The Claude Console organization has no usable API credits. "
    "Add some under Billing in the Claude Console (platform.claude.com)."
)
MAX_API_MESSAGE = 200
WRONG_FORMAT = "The reply was cut short or did not match the required format."


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def cost_usd(tier: Tier, input_tokens: int, output_tokens: int, cache_write: int = 0, cache_read: int = 0) -> float:
    """The cost of one request. Never pass summed usage: the long-prompt price is per request."""
    price_in, price_out = PRICES[tier]
    if tier in LONG_PROMPT and input_tokens + cache_write + cache_read > LONG_PROMPT[tier][0]:
        _, price_in, price_out = LONG_PROMPT[tier]
    total = (
        input_tokens * price_in
        + cache_write * price_in * CACHE_WRITE
        + cache_read * price_in * CACHE_READ[tier]
        + output_tokens * price_out
    )
    return total / 1_000_000


def _is_auth_error(exc: BaseException) -> bool:
    if isinstance(exc, anthropic.AuthenticationError):
        return True
    credential_errors = tuple(
        cls
        for cls in (getattr(anthropic, "CredentialsError", None), getattr(anthropic, "WorkloadIdentityError", None))
        if isinstance(cls, type)
    )
    if credential_errors and isinstance(exc, credential_errors):
        return True
    # With no credentials at all the SDK raises a plain TypeError at request time.
    return isinstance(exc, TypeError) and "authentication" in str(exc).lower()


def _api_message(exc: anthropic.APIStatusError) -> str:
    """The API's own error text as one short line, with anything shaped like a key removed."""
    message = getattr(exc, "api_message", None)
    if not isinstance(message, str):
        return ""
    message = re.sub(r"sk-ant-[A-Za-z0-9_-]+", "[key]", message)
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", message).split())[:MAX_API_MESSAGE]


def _is_billing_error(exc: BaseException) -> bool:
    if not isinstance(exc, anthropic.APIStatusError):
        return False
    if exc.status_code == 402 or getattr(exc, "type", None) == "billing_error":
        return True
    return exc.status_code == 400 and "credit balance is too low" in _api_message(exc).lower()


def explain_error(exc: BaseException) -> str:
    """A plain sentence for a failed call. Never includes request headers or keys."""
    if _is_auth_error(exc):
        return f"No working Claude credentials were found. {SIGN_IN_HINT}"
    if _is_billing_error(exc):
        return NO_CREDITS
    if isinstance(exc, anthropic.PermissionDeniedError):
        return "These credentials are not allowed to use this model."
    if isinstance(exc, anthropic.NotFoundError):
        return "The model or API endpoint was not found. Check the model name settings."
    if isinstance(exc, anthropic.RateLimitError):
        return "Claude is rate limiting requests. Try again later."
    if isinstance(exc, anthropic.APIStatusError):
        detail = _api_message(exc) if exc.status_code == 400 else ""
        return f"The Claude API returned an error (HTTP {exc.status_code})." + (f" {detail}" if detail else "")
    if isinstance(exc, anthropic.APITimeoutError):
        return "The Claude API did not answer in time."
    if isinstance(exc, anthropic.APIConnectionError):
        return "The Claude API could not be reached. Check the network connection."
    return f"The call to Claude failed ({type(exc).__name__})."


class AIClient:
    """Shared across jobs: the SDK client, model names and a cached availability check."""

    def __init__(self, client: Any = None, client_factory: Callable[[], Any] | None = None):
        self._client = client
        self._owns_client = client is None
        self._factory = client_factory or (lambda: anthropic.AsyncAnthropic())
        self.models: dict[Tier, str] = {
            "sonnet": os.environ.get("HAASCAM_SONNET_MODEL") or DEFAULT_MODELS["sonnet"],
            "haiku": os.environ.get("HAASCAM_HAIKU_MODEL") or DEFAULT_MODELS["haiku"],
        }
        self.effort: dict[Tier, str] = {
            "sonnet": os.environ.get("HAASCAM_SONNET_EFFORT") or DEFAULT_EFFORT["sonnet"],
            "haiku": os.environ.get("HAASCAM_HAIKU_EFFORT") or DEFAULT_EFFORT["haiku"],
        }
        self._cache: tuple[float, bool, str] | None = None

    def sdk(self) -> Any:
        if self._client is None:
            self._client = self._factory()
        return self._client

    def mark_unavailable(self, reason: str) -> None:
        self._cache = (time.monotonic(), False, reason)

    async def availability(self, force: bool = False) -> tuple[bool, str]:
        """(available, plain reason). Uses a free models-list call, cached for a short while."""
        if not force and self._cache and time.monotonic() - self._cache[0] < AVAILABILITY_TTL:
            return self._cache[1], self._cache[2]
        try:
            client = self.sdk()
            if hasattr(client, "with_options"):
                client = client.with_options(timeout=8.0, max_retries=0)
            await client.models.list(limit=1)
            result = (True, "Claude is connected.")
        except anthropic.RateLimitError:
            result = (True, "Claude is connected but currently rate limiting.")
        except Exception as exc:  # any failure here means rules mode, never a crash
            result = (False, explain_error(exc))
            if self._owns_client and _is_auth_error(exc):
                self._client = None  # credentials are resolved again on the next check
        self._cache = (time.monotonic(), *result)
        return result


class TaskLog:
    """The execution log. `rows` is the job's own list so changes are visible while running."""

    def __init__(self, rows: list[AgentTask] | None = None, on_change: Callable[[], None] | None = None):
        self.rows = rows if rows is not None else []
        self._on_change = on_change or (lambda: None)

    def add(self, **fields: Any) -> AgentTask:
        next_id = max((row.id for row in self.rows), default=0) + 1
        row = AgentTask(id=next_id, started_at=now_iso(), **fields)
        self.rows.append(row)
        self.changed()
        return row

    def changed(self) -> None:
        try:
            self._on_change()
        except OSError:
            logger.exception("Could not save the execution log")


@dataclass
class TaskResult(Generic[SchemaT]):
    value: SchemaT
    tier: str  # "sonnet" | "haiku" | "rules": what actually produced `value`
    model: str | None = None


@dataclass
class _Attempt:
    row: AgentTask
    value: Any = None
    error: str = ""
    ran: bool = False  # a model produced a reply (even an unusable one)


@dataclass
class _Usage:
    input: int = 0
    output: int = 0
    cost: float = 0.0

    def add(self, tier: Tier, usage: Any) -> None:
        """Add one request's usage. `input` counts the whole prompt, cached or not."""
        fresh = getattr(usage, "input_tokens", 0) or 0
        output = getattr(usage, "output_tokens", 0) or 0
        cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
        cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
        self.input += fresh + cache_write + cache_read
        self.output += output
        self.cost += cost_usd(tier, fresh, output, cache_write, cache_read)


class Session:
    """One pipeline run or question: remembers failures so failing calls are not repeated."""

    def __init__(self, ai: AIClient, log: TaskLog):
        self.ai = ai
        self.log = log
        self.blocked: str | None = None  # why no model may be called any more
        self.blocked_tiers: dict[Tier, str] = {}
        self._started = False

    async def start(self) -> None:
        if not self._started:
            self._started = True
            available, detail = await self.ai.availability()
            if not available:
                self.blocked = detail

    async def run_task(
        self,
        agent: str,
        task_kind: str,
        context: dict[str, Any],
        schema: type[SchemaT],
        system: str,
        payload: Any,
        fallback: Callable[[], SchemaT],
        describe: Callable[[SchemaT], str] | None = None,
    ) -> TaskResult[SchemaT]:
        await self.start()
        routed = route(task_kind, context)
        describe = describe or (lambda value: str(getattr(value, "summary", "") or ""))
        args = (agent, task_kind, schema, system, payload, describe)

        attempt: _Attempt | None = None
        tier: Tier = routed.tier
        reason = routed.reason
        if not self.blocked and tier not in self.blocked_tiers:
            attempt = await self._attempt(tier, reason, *args)
            low = getattr(attempt.value, "confidence", None) == "low"
            if attempt.value is not None and not (tier == "haiku" and low):
                return TaskResult(attempt.value, tier, attempt.row.model)
            if tier == "haiku":
                why = "low confidence" if attempt.value is not None else "the Haiku call failed"
                tier, reason = "sonnet", f"Escalated from Haiku: {why}."
                if not self.blocked and tier not in self.blocked_tiers:
                    attempt = await self._attempt(tier, reason, *args)
                    if attempt.value is not None:
                        return TaskResult(attempt.value, tier, attempt.row.model)

        value = fallback()
        why = self.blocked or self.blocked_tiers.get(tier) or (attempt.error if attempt else "")
        summary = describe(value)[:600]
        if attempt is not None and not attempt.ran and attempt.value is None:
            # Nothing ran for that row, so it becomes the rules row itself.
            attempt.row.tier = "rules"
            attempt.row.status = "fallback"
            attempt.row.summary = summary
            self.log.changed()
        else:
            self.log.add(
                agent=agent,
                task=task_kind,
                tier="rules",
                requested_tier=tier,
                model=None,
                route_reason=reason,
                status="fallback",
                summary=summary,
                error=why or None,
            )
        return TaskResult(value, "rules", None)

    async def _attempt(
        self,
        tier: Tier,
        reason: str,
        agent: str,
        task_kind: str,
        schema: type[SchemaT],
        system: str,
        payload: Any,
        describe: Callable[[SchemaT], str],
    ) -> _Attempt:
        row = self.log.add(
            agent=agent,
            task=task_kind,
            tier=tier,
            requested_tier=tier,
            model=None,
            route_reason=reason,
            status="running",
        )
        attempt = _Attempt(row)
        usage = _Usage()
        started = time.monotonic()
        model_ran: str | None = None

        def record() -> None:
            """What the calls so far took and cost, whatever happened afterwards."""
            row.seconds = round(time.monotonic() - started, 2)
            row.model = model_ran
            row.input_tokens = usage.input
            row.output_tokens = usage.output
            row.cost_usd = round(usage.cost, 6)

        try:
            for try_number in (1, 2):
                response = await self._call(tier, schema, system, payload)
                attempt.ran = True
                model_ran = getattr(response, "model", None)
                usage.add(tier, getattr(response, "usage", None))
                stop = response.stop_reason
                if stop == "end_turn":
                    # Content is only read, and checked against the schema, for a completed reply.
                    try:
                        attempt.value = _parsed(response, schema)
                        break
                    except pydantic.ValidationError:
                        attempt.error = WRONG_FORMAT
                elif stop == "schema_enforcement_failed":
                    attempt.error = WRONG_FORMAT
                else:
                    attempt.error = {
                        "refusal": "The model declined the request.",
                        "max_tokens": "The model ran out of output tokens.",
                    }.get(stop, f"The model stopped early ({stop}).")
                    break
        except asyncio.CancelledError:
            row.status, row.error = "failed", "Cancelled: a newer run replaced this one."
            record()
            self.log.changed()
            raise
        except Exception as exc:  # a model call must never fail the job
            attempt.error = explain_error(exc)
            if _is_auth_error(exc) or _is_billing_error(exc):
                self.blocked = attempt.error
                self.ai.mark_unavailable(attempt.error)
            elif isinstance(exc, (anthropic.PermissionDeniedError, anthropic.NotFoundError)):
                self.blocked_tiers[tier] = attempt.error
            else:
                logger.warning("Claude call failed for %s: %s", task_kind, type(exc).__name__)

        record()
        if attempt.value is not None:
            row.status = "done"
            row.summary = describe(attempt.value)[:600]
            if getattr(attempt.value, "confidence", None) == "low":
                row.summary = f"Low confidence. {row.summary}".strip()
            if model_ran and not model_ran.startswith(self.ai.models[tier]):
                row.summary = f"{row.summary} (Served by fallback model; cost estimated at {tier} rates.)".strip()
        else:
            row.status, row.error = "failed", attempt.error
            if not attempt.ran:
                row.tier = "rules"
        self.log.changed()
        return attempt

    async def _call(self, tier: Tier, schema: type[SchemaT], system: str, payload: Any) -> Any:
        client = self.ai.sdk()
        if hasattr(client, "with_options"):
            client = client.with_options(max_retries=MAX_RETRIES)
        params: dict[str, Any] = {
            "model": self.ai.models[tier],
            "max_tokens": MAX_TOKENS[tier],
            "system": [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}],
            "messages": [{"role": "user", "content": user_message(payload)}],
            "output_config": {
                "effort": self.ai.effort[tier],
                "format": {"type": "json_schema", "schema": anthropic.transform_schema(schema)},
            },
            "timeout": TIMEOUT[tier],
        }
        # create(), not parse(): parse() validates before stop_reason and usage can be read.
        if tier == "sonnet" and _accepts_fallbacks(client):
            return await client.beta.messages.create(**params, betas=[FALLBACK_BETA], fallbacks="default")
        return await client.messages.create(**params)


def _accepts_fallbacks(client: Any) -> bool:
    create = getattr(getattr(getattr(client, "beta", None), "messages", None), "create", None)
    if create is None:
        return False
    parameters = inspect.signature(create).parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters.values()):
        return True
    return "fallbacks" in parameters and "betas" in parameters


def _parsed(response: Any, schema: type[SchemaT]) -> SchemaT:
    """The last text block, validated against the schema. Thinking blocks may come first.

    Raises pydantic.ValidationError if the text is missing, not JSON or the wrong shape.
    """
    text = next((block.text for block in reversed(response.content) if block.type == "text"), "")
    return schema.model_validate_json(text)
