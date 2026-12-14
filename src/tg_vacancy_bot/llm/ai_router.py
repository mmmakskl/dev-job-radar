"""Bounded, free-only routing for OpenAI-compatible AI APIs."""

from __future__ import annotations

import asyncio
import email.utils
import fcntl
import json
import logging
import math
import os
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Awaitable, Callable, Mapping
from zoneinfo import ZoneInfo

from openai import APIConnectionError, APITimeoutError, AsyncOpenAI

from tg_vacancy_bot import config

logger = logging.getLogger(__name__)
MAX_COOLDOWN = 24 * 60 * 60
SHORT_WAIT = 10
GEMINI_SHORT_WAIT = 60
TRANSIENT_ATTEMPTS = 3
CLOUDFLARE_MAX_OUTPUT_TOKENS = 2048
_DURATION = re.compile(
    r"(?:(\d+(?:\.\d+)?)h)?(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?$"
)


@dataclass(frozen=True)
class AIModel:
    provider: str
    model: str
    daily_requests: int
    quality: int
    speed: int
    free: bool = True

    def __post_init__(self) -> None:
        if not self.free or self.daily_requests <= 0:
            raise ValueError("paid or unbounded AI models are not permitted")

    @property
    def key(self) -> str:
        return f"{self.provider}/{self.model}"


# Account-specific limits can be lower; these are selection hints, not promises.
FREE_MODELS = (
    AIModel("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast", 1000, 5, 5),
    AIModel("gemini", "gemini-3.5-flash-lite", 500, 4, 4),
    AIModel("gemini", "gemini-3.6-flash", 20, 4, 2),
    AIModel("gemini", "gemini-3.8-flash", 20, 4, 1),
    AIModel("gemini", "gemini-3.1-flash-lite", 500, 3, 4),
    AIModel("openrouter", "meta/muse-ember-1.1:free", 50, 3, 3),
)
_BASE_URLS = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai/",
    "openrouter": "https://openrouter.ai/api/v1",
}
_QUOTA_CODES = {
    "rate_limit_exceeded",
    "rate_limited",
    "resource_exhausted",
    "quota_exceeded",
}
_CAPACITY_CODES = {"backend_out_of_capacity", "3040", "3505", "3801"}


class AIRouterError(RuntimeError):
    """Safe category only; provider response bodies never enter logs."""

    def __init__(self, reason: str, *, retry_after_seconds: float | None = None):
        super().__init__(reason)
        self.retry_after_seconds = retry_after_seconds


def _duration_seconds(value: object, now: float) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
        if math.isfinite(number):
            return max(0.0, number - now if number > 1_000_000_000 else number)
    except ValueError:
        pass
    match = _DURATION.fullmatch(text)
    if match and any(part is not None for part in match.groups()):
        hours, minutes, seconds = (float(part or 0) for part in match.groups())
        return hours * 3600 + minutes * 60 + seconds
    try:
        parsed = email.utils.parsedate_to_datetime(text)
        if parsed.tzinfo is not None:
            return max(0.0, parsed.timestamp() - now)
    except (TypeError, ValueError, IndexError):
        pass
    try:
        return max(
            0.0, datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp() - now
        )
    except ValueError:
        return None


def _error_details(
    error: Exception, now: float
) -> tuple[int | None, str, Mapping[str, str], float | None]:
    status = getattr(error, "status_code", None)
    response = getattr(error, "response", None)
    headers = (
        getattr(response, "headers", None) or getattr(error, "headers", None) or {}
    )
    body: dict = {}
    payload_text = ""
    if response is not None:
        try:
            decoded = response.json()
            if isinstance(decoded, dict):
                body = decoded
                payload_text = json.dumps(decoded).casefold()
            elif isinstance(decoded, list) and decoded:
                first = decoded[0]
                if isinstance(first, dict):
                    body = first
                elif isinstance(first, str):
                    body = {"error": {"message": first}}
                payload_text = json.dumps(decoded).casefold()
        except (TypeError, ValueError, AttributeError):
            pass
    nested = body.get("error")
    if nested is None and isinstance(body.get("errors"), list) and body["errors"]:
        nested = body["errors"][0]
    details = nested if isinstance(nested, dict) else body
    code = str(details.get("code") or details.get("status") or "").casefold()
    message = str(details.get("message", "")).casefold()
    if (
        status == 429
        and "free tier" in payload_text
        and "quota" in payload_text
        and ("per day" in payload_text or "requests per day" in payload_text)
    ):
        code = "daily_quota"
    # Workers AI has returned 4006 for both daily quota and temporary
    # capacity. The code alone must never decide whether to switch models.
    if code == "4006":
        if "daily free allocation" in message and (
            "used up" in message or "exceeded" in message
        ):
            code = "3036"
        elif "temporarily at capacity" in message:
            code = "3040"
        elif "rate limit" in message:
            code = "rate_limit_exceeded"
    if code in {"", "429"} and "rate limit" in message:
        code = "rate_limit_exceeded"
    retry = _duration_seconds(headers.get("retry-after"), now)
    reset_keys = (
        "x-ratelimit-reset-requests",
        "x-ratelimit-reset-tokens",
        "x-ratelimit-reset",
    )
    for key in reset_keys:
        reset = _duration_seconds(headers.get(key), now)
        if reset is not None and (
            retry is None
            or headers.get("x-ratelimit-remaining-requests") == "0"
            and key == "x-ratelimit-reset-requests"
            or headers.get("x-ratelimit-remaining-tokens") == "0"
            and key == "x-ratelimit-reset-tokens"
        ):
            retry = max(retry or 0, reset)
    if retry is None:
        for item in details.get("details", body.get("details", [])):
            if isinstance(item, dict):
                retry = _duration_seconds(item.get("retryDelay"), now)
                if retry is not None:
                    break
    if code == "3036":
        retry = max(retry or 0, 86400 - now % 86400)
    if code == "daily_quota":
        pacific = datetime.fromtimestamp(now, ZoneInfo("America/Los_Angeles"))
        next_midnight = (pacific + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
        retry = max(retry or 0, next_midnight.timestamp() - now)
    return status, code, headers, retry


def _confirmed_limit(
    provider: str, status: int | None, code: str, headers: Mapping[str, str]
) -> bool:
    if status != 429 or code in _CAPACITY_CODES:
        return False
    if provider == "gemini":
        return True
    if provider == "cloudflare":
        return code == "3036" or code in _QUOTA_CODES or "retry-after" in headers
    remaining = headers.get("x-ratelimit-remaining")
    return code in _QUOTA_CODES or remaining == "0" or "retry-after" in headers


class AIRouter:
    def __init__(
        self,
        models: tuple[AIModel, ...],
        request: Callable[..., Awaitable[tuple[object, Mapping[str, str]]]],
        state_path: Path,
        *,
        now: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.models = models
        self.request = request
        self.state_path = state_path
        self.now = now
        self.sleep = sleep

    def _state(self, update: tuple[str, dict] | None = None) -> dict:
        """Serialize short metadata transactions across collector processes."""
        path = self.state_path
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(str(path) + ".lock", "a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                state = json.loads(path.read_text()) if path.exists() else {}
                if not isinstance(state, dict):
                    raise ValueError("invalid router state")
                if update:
                    key, value = update
                    state[key] = {**state.get(key, {}), **value}
                    descriptor, temporary = tempfile.mkstemp(
                        dir=path.parent, prefix=".ai-router-"
                    )
                    try:
                        with os.fdopen(descriptor, "w") as output:
                            json.dump(state, output, separators=(",", ":"))
                            output.flush()
                            os.fsync(output.fileno())
                        os.replace(temporary, path)
                        directory = os.open(path.parent, os.O_RDONLY)
                        try:
                            os.fsync(directory)
                        finally:
                            os.close(directory)
                    finally:
                        if os.path.exists(temporary):
                            os.unlink(temporary)
                return state
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    async def _read(self) -> dict:
        try:
            return await asyncio.to_thread(self._state)
        except (OSError, ValueError, TypeError) as error:
            raise AIRouterError("router_state_unavailable") from error

    async def _update(self, key: str, value: dict) -> None:
        try:
            await asyncio.to_thread(self._state, (key, value))
        except (OSError, ValueError, TypeError) as error:
            raise AIRouterError("router_state_unavailable") from error

    def _choose(self, state: dict, attempted: set[str]) -> AIModel | None:
        now = self.now()
        available = [
            model
            for model in self.models
            if model.key not in attempted
            and float(state.get(model.key, {}).get("blocked_until", 0)) <= now
        ]
        if not available:
            return None
        return max(
            available,
            key=lambda model: (
                model.quality * 1000
                + model.speed * 100
                + min(
                    model.daily_requests,
                    int(
                        state.get(model.key, {}).get("remaining", model.daily_requests)
                    ),
                )
                / 10,
                model.daily_requests,
            ),
        )

    async def complete(
        self, *, messages: list[dict], response_format: dict, temperature: float
    ) -> object:
        attempted: set[str] = set()
        while True:
            state = await self._read()
            model = self._choose(state, attempted)
            if model is None:
                if not self.models:
                    raise AIRouterError("no_ai_provider")
                earliest = min(
                    (
                        float(state.get(item.key, {}).get("blocked_until", 0))
                        - self.now()
                        for item in self.models
                        if float(state.get(item.key, {}).get("blocked_until", 0))
                        > self.now()
                    ),
                    default=60.0,
                )
                raise AIRouterError(
                    "all_models_limited",
                    retry_after_seconds=max(1.0, min(MAX_COOLDOWN, earliest)),
                )
            short_wait_used = False
            for attempt in range(TRANSIENT_ATTEMPTS):
                from tg_vacancy_bot.llm.langfuse_tracing import (
                    start_mistral_observation,
                )

                observation = start_mistral_observation(
                    name='ai-provider-request',
                    model=model.model,
                    provider=model.provider,
                    attempt=attempt + 1,
                    temperature=temperature,
                    input_content=messages if config.LANGFUSE_CAPTURE_CONTENT else None,
                )
                try:
                    response, headers = await self.request(
                        model,
                        messages=messages,
                        response_format=response_format,
                        temperature=temperature,
                    )
                    if observation:
                        output = None
                        if config.LANGFUSE_CAPTURE_CONTENT:
                            choices = getattr(response, 'choices', None) or []
                            if choices:
                                output = getattr(
                                    getattr(choices[0], 'message', None),
                                    'content',
                                    None,
                                )
                        observation.finish(response=response, output_content=output)
                    remaining = headers.get("x-ratelimit-remaining-requests")
                    if remaining is not None and remaining.isdigit():
                        await self._update(model.key, {"remaining": int(remaining)})
                    return response
                except asyncio.CancelledError:
                    if observation:
                        observation.finish(error=asyncio.CancelledError())
                    raise
                except Exception as error:
                    if observation:
                        observation.finish(error=error)
                    status, code, headers, delay = _error_details(error, self.now())
                    if _confirmed_limit(model.provider, status, code, headers):
                        delay = min(MAX_COOLDOWN, delay if delay is not None else 60.0)
                        short_wait = (
                            GEMINI_SHORT_WAIT
                            if model.provider == "gemini"
                            else SHORT_WAIT
                        )
                        if delay <= short_wait and not short_wait_used:
                            short_wait_used = True
                            await self.sleep(max(1.0, delay))
                            continue
                        await self._update(
                            model.key,
                            {
                                "blocked_until": self.now() + max(1.0, delay),
                                "remaining": 0,
                            },
                        )
                        logger.warning(
                            "AI model limited: provider=%s model=%s status=%s retry_seconds=%d",
                            model.provider,
                            model.model,
                            status,
                            int(delay),
                        )
                        attempted.add(model.key)
                        break
                    transient = (
                        isinstance(
                            error,
                            (
                                TimeoutError,
                                ConnectionError,
                                APIConnectionError,
                                APITimeoutError,
                            ),
                        )
                        or isinstance(status, int)
                        and status >= 500
                        or status == 429
                        and code in _CAPACITY_CODES
                    )
                    if transient:
                        if attempt + 1 < TRANSIENT_ATTEMPTS:
                            await self.sleep(0.5 * 2**attempt)
                            continue
                        raise AIRouterError(
                            "provider_transient",
                            retry_after_seconds=max(30.0, min(300.0, delay or 60.0)),
                        ) from None
                    logger.error(
                        "AI request failed without switch: provider=%s model=%s status=%s",
                        model.provider,
                        model.model,
                        status,
                    )
                    raise AIRouterError("provider_configuration") from None


_clients: dict[str, AsyncOpenAI] = {}


async def _send(model: AIModel, **kwargs) -> tuple[object, Mapping[str, str]]:
    keys = {
        "cloudflare": config.CLOUDFLARE_API_TOKEN,
        "gemini": config.GEMINI_API_KEY,
        "openrouter": config.OPENROUTER_API_KEY,
    }
    client = _clients.get(model.provider)
    if client is None:
        base_url = (
            f"https://api.cloudflare.com/client/v4/accounts/{config.CLOUDFLARE_ACCOUNT_ID}/ai/v1"
            if model.provider == "cloudflare"
            else _BASE_URLS[model.provider]
        )
        client = AsyncOpenAI(api_key=keys[model.provider], base_url=base_url)
        _clients[model.provider] = client
    options = dict(kwargs)
    if model.provider == "cloudflare":
        # This model defaults to 256 output tokens, which truncates the
        # structured vacancy decision before its closing JSON fields.
        options.setdefault("max_tokens", CLOUDFLARE_MAX_OUTPUT_TOKENS)
    if (
        model.provider == "cloudflare"
        and options.get("response_format", {}).get("type") == "json_schema"
    ):
        schema = options["response_format"]["json_schema"]
        options["response_format"] = {
            "type": "json_schema",
            "json_schema": schema.get("schema", schema),
        }
    if model.provider == "openrouter":
        options["extra_body"] = {"provider": {"require_parameters": True}}
    raw = await client.with_options(
        max_retries=0, timeout=60
    ).chat.completions.with_raw_response.create(model=model.model, **options)
    return raw.parse(), raw.headers


def configured_models() -> tuple[AIModel, ...]:
    if bool(config.CLOUDFLARE_API_TOKEN) != bool(config.CLOUDFLARE_ACCOUNT_ID):
        raise AIRouterError("cloudflare_configuration")
    keys = {
        "cloudflare": config.CLOUDFLARE_API_TOKEN,
        "gemini": config.GEMINI_API_KEY,
        "openrouter": config.OPENROUTER_API_KEY,
    }
    return tuple(model for model in FREE_MODELS if keys[model.provider])


async def complete_chat(
    *, messages: list[dict], response_format: dict, temperature: float
) -> object:
    """Use only the static free allowlist, with bounded quota-aware failover."""
    router = AIRouter(
        configured_models(),
        _send,
        Path(config.DATA_DIR or "data") / "admin" / "ai-router-state.json",
    )
    return await router.complete(
        messages=messages, response_format=response_format, temperature=temperature
    )
