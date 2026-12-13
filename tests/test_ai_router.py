"""Offline routing contract for the free AI API pool."""

import asyncio
from types import SimpleNamespace

import pytest

from tg_vacancy_bot import config
from tg_vacancy_bot.llm import ai_router
from tg_vacancy_bot.llm.ai_router import AIModel, AIRouter, AIRouterError, FREE_MODELS


class APIError(Exception):
    def __init__(self, status, *, body=None, headers=None):
        super().__init__("redacted provider error")
        self.status_code = status
        self.response = SimpleNamespace(headers=headers or {}, json=lambda: body or {})


MODELS = (
    AIModel("cloudflare", "@cf/meta/llama-3.3-70b-instruct-fp8-fast", 1000, 5, 5),
    AIModel("gemini", "gemini-3.5-flash-lite", 500, 4, 4),
    AIModel("openrouter", "meta/muse-ember-1.1:free", 50, 3, 3),
)


def run(router):
    return asyncio.run(
        router.complete(
            messages=[{"role": "user", "content": "synthetic"}],
            response_format={"type": "json_schema"},
            temperature=0.1,
        )
    )


def test_openrouter_allowlist_uses_verified_free_model():
    assert [item.model for item in FREE_MODELS if item.provider == 'openrouter'] == [
        'meta/muse-ember-1.1:free'
    ]


def test_confirmed_daily_quota_switches_once_and_survives_restart(tmp_path):
    now = [1000.0]
    calls = []

    async def request(model, **_kwargs):
        calls.append(model.model)
        if model.provider == "cloudflare":
            raise APIError(
                429,
                body={"errors": [{"code": 3036}]},
                headers={
                    "retry-after": "7200",
                },
            )
        return "ok", {"x-ratelimit-remaining-requests": "40"}

    path = tmp_path / "router.json"
    router = AIRouter(MODELS, request, path, now=lambda: now[0])
    assert run(router) == "ok"
    assert calls == [
        "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
        "gemini-3.5-flash-lite",
    ]
    assert run(AIRouter(MODELS, request, path, now=lambda: now[0])) == "ok"
    assert calls[-1] == "gemini-3.5-flash-lite"
    now[0] += 86401
    assert run(AIRouter(MODELS, request, path, now=lambda: now[0])) == "ok"
    assert calls[-2:] == [
        "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
        "gemini-3.5-flash-lite",
    ]


def test_cloudflare_4006_daily_allocation_switches_until_reset(tmp_path):
    calls = []

    async def request(model, **_kwargs):
        calls.append(model.provider)
        if model.provider == 'cloudflare':
            raise APIError(
                429,
                body={
                    'errors': [
                        {
                            'code': 4006,
                            'message': 'You have used up your daily free allocation of 10,000 neurons',
                        }
                    ]
                },
            )
        return 'ok', {}

    router = AIRouter(MODELS, request, tmp_path / 'state', now=lambda: 1000.0)
    assert run(router) == 'ok'
    assert calls == ['cloudflare', 'gemini']
    state = router._state()
    assert state[MODELS[0].key]['blocked_until'] - 1000 >= 23 * 3600


def test_cloudflare_4006_capacity_retries_same_model(tmp_path):
    calls = []
    delays = []

    async def request(model, **_kwargs):
        calls.append(model.provider)
        if len(calls) == 1:
            raise APIError(
                429,
                body={
                    'errors': [
                        {'code': 4006, 'message': 'Service temporarily at capacity'}
                    ]
                },
            )
        return 'ok', {}

    async def sleep(seconds):
        delays.append(seconds)

    assert run(AIRouter(MODELS, request, tmp_path / 'state', sleep=sleep)) == 'ok'
    assert calls == ['cloudflare', 'cloudflare']
    assert delays == [0.5]


def test_short_retry_after_stays_on_same_model(tmp_path):
    calls = []
    delays = []

    async def request(model, **_kwargs):
        calls.append(model.model)
        if len(calls) == 1:
            raise APIError(429, headers={"retry-after": "2"})
        return "ok", {}

    async def sleep(seconds):
        delays.append(seconds)

    assert run(AIRouter(MODELS, request, tmp_path / "state", sleep=sleep)) == "ok"
    assert calls == ["@cf/meta/llama-3.3-70b-instruct-fp8-fast"] * 2
    assert delays == [2]


def test_gemini_short_limit_without_header_waits_before_switch(tmp_path):
    calls = []
    delays = []

    async def request(model, **_kwargs):
        calls.append(model.provider)
        if len(calls) == 1:
            raise APIError(429, body={'error': {'status': 'RESOURCE_EXHAUSTED'}})
        return 'ok', {}

    async def sleep(seconds):
        delays.append(seconds)

    models = (MODELS[1], MODELS[2])
    assert run(AIRouter(models, request, tmp_path / 'state', sleep=sleep)) == 'ok'
    assert calls == ['gemini', 'gemini']
    assert delays == [60]


def test_gemini_daily_quota_list_blocks_until_pacific_reset(tmp_path):
    from datetime import datetime, timezone

    now = datetime(2026, 12, 13, 11, tzinfo=timezone.utc).timestamp()
    calls = []

    async def request(model, **_kwargs):
        calls.append(model.model)
        if model.model == 'gemini-3.5-flash-lite':
            raise APIError(
                429,
                body=[
                    {
                        'error': {
                            'message': 'Free tier quota exceeded: requests per day, limit: 500'
                        }
                    }
                ],
            )
        return 'ok', {}

    models = (
        MODELS[1],
        AIModel('gemini', 'gemini-3.1-flash-lite', 500, 3, 4),
        MODELS[2],
    )

    async def sleep(_seconds):
        pass

    router = AIRouter(models, request, tmp_path / 'state', now=lambda: now, sleep=sleep)
    assert run(router) == 'ok'
    assert calls == ['gemini-3.5-flash-lite', 'gemini-3.1-flash-lite']
    assert router._state()[models[0].key]['blocked_until'] - now >= 20 * 3600


def test_verified_gemini_fallback_is_in_free_allowlist():
    assert 'gemini-3.1-flash-lite' in [
        model.model for model in FREE_MODELS if model.provider == 'gemini'
    ]


def test_verified_free_flash_models_remain_available_after_lite_daily_limits():
    models = {model.model: model for model in FREE_MODELS if model.provider == 'gemini'}
    assert {'gemini-3.6-flash', 'gemini-3.8-flash'} <= models.keys()
    assert all(models[name].free for name in ('gemini-3.6-flash', 'gemini-3.8-flash'))


def test_router_switches_to_verified_flash_after_both_lite_models_limit(tmp_path):
    calls = []

    async def request(model, **_kwargs):
        calls.append(model.model)
        if model.model in {'gemini-3.5-flash-lite', 'gemini-3.1-flash-lite'}:
            raise APIError(
                429,
                body=[
                    {'error': {'message': 'Free tier quota exceeded: requests per day'}}
                ],
            )
        return 'ok', {}

    models = tuple(model for model in FREE_MODELS if model.provider == 'gemini')
    router = AIRouter(models, request, tmp_path / 'state')
    assert run(router) == 'ok'
    assert calls[-1] in {'gemini-3.6-flash', 'gemini-3.8-flash'}


@pytest.mark.parametrize("error", [TimeoutError(), APIError(503)])
def test_transient_error_retries_same_model_without_switch(tmp_path, error):
    calls = []
    delays = []

    async def request(model, **_kwargs):
        calls.append(model.model)
        if len(calls) < 3:
            raise error
        return "ok", {}

    async def sleep(seconds):
        delays.append(seconds)

    assert run(AIRouter(MODELS, request, tmp_path / "state", sleep=sleep)) == "ok"
    assert calls == ["@cf/meta/llama-3.3-70b-instruct-fp8-fast"] * 3
    assert delays == [0.5, 1.0]


def test_exhausted_transient_retries_pause_replay_without_switch(tmp_path):
    calls = []

    async def request(model, **_kwargs):
        calls.append(model.provider)
        raise APIError(503)

    async def sleep(_seconds):
        pass

    with pytest.raises(AIRouterError, match='provider_transient') as failure:
        run(AIRouter(MODELS, request, tmp_path / 'state', sleep=sleep))
    assert calls == ['cloudflare'] * 3
    assert failure.value.retry_after_seconds is not None
    assert failure.value.retry_after_seconds >= 30


@pytest.mark.parametrize("status", [400, 401, 403, 422])
def test_bad_request_and_credentials_never_switch(tmp_path, status):
    calls = []

    async def request(model, **_kwargs):
        calls.append(model.model)
        raise APIError(status)

    with pytest.raises(AIRouterError, match="provider_configuration"):
        run(AIRouter(MODELS, request, tmp_path / "state"))
    assert calls == ["@cf/meta/llama-3.3-70b-instruct-fp8-fast"]


def test_unconfirmed_429_does_not_switch(tmp_path):
    calls = []

    async def request(model, **_kwargs):
        calls.append(model.model)
        raise APIError(429, body={"errors": [{"code": 3040}]})

    with pytest.raises(AIRouterError, match="provider_transient"):
        run(
            AIRouter(
                MODELS, request, tmp_path / "state", sleep=lambda _: asyncio.sleep(0)
            )
        )
    assert calls == ["@cf/meta/llama-3.3-70b-instruct-fp8-fast"] * 3


def test_all_exhausted_has_bounded_retry_and_no_paid_models(tmp_path):
    calls = []

    async def request(model, **_kwargs):
        calls.append(model.model)
        raise APIError(429, headers={"retry-after": "3600"})

    with pytest.raises(AIRouterError, match="all_models_limited") as error:
        run(AIRouter(MODELS, request, tmp_path / "state"))
    assert len(calls) == len(MODELS)
    assert 0 < error.value.retry_after_seconds <= 3600
    with pytest.raises(ValueError, match="paid"):
        AIModel("openrouter", "some-paid-model", 1000, 5, 5, free=False)


def test_daily_reset_beats_short_retry_after(tmp_path):
    calls = []
    delays = []

    async def request(model, **_kwargs):
        calls.append(model.provider)
        if model.provider == "cloudflare":
            raise APIError(
                429,
                body={"errors": [{"code": 3036}]},
                headers={
                    "retry-after": "1",
                    "x-ratelimit-reset": "7200",
                },
            )
        return "ok", {}

    async def sleep(seconds):
        delays.append(seconds)

    assert run(AIRouter(MODELS, request, tmp_path / "state", sleep=sleep)) == "ok"
    assert calls == ["cloudflare", "gemini"]
    assert delays == []


def test_openrouter_body_confirms_rate_limit(tmp_path):
    calls = []

    async def request(model, **_kwargs):
        calls.append(model.provider)
        if model.provider == "openrouter":
            raise APIError(
                429, body={"error": {"code": 429, "message": "Rate limit exceeded"}}
            )
        return "ok", {}

    models = (
        AIModel("openrouter", "meta/muse-ember-1.1:free", 50, 5, 5),
        MODELS[1],
    )
    assert run(AIRouter(models, request, tmp_path / "state")) == "ok"
    assert calls == ["openrouter", "gemini"]


def test_gemini_retry_info_controls_recovery(tmp_path):
    calls = []

    async def request(model, **_kwargs):
        calls.append(model.provider)
        if model.provider == "gemini":
            raise APIError(
                429,
                body={
                    "error": {
                        "status": "RESOURCE_EXHAUSTED",
                        # Longer than the short same-model wait, so fail over.
                        "details": [{"retryDelay": "90s"}],
                    }
                },
            )
        return "ok", {}

    models = (MODELS[1], MODELS[2])
    assert run(AIRouter(models, request, tmp_path / "state")) == "ok"
    assert calls == ["gemini", "openrouter"]


def test_configured_pool_ignores_groq_and_requires_cloudflare_account(monkeypatch):
    monkeypatch.setattr(config, "GROQ_API_KEY", "unused", raising=False)
    monkeypatch.setattr(config, "CLOUDFLARE_API_TOKEN", "fake", raising=False)
    monkeypatch.setattr(config, "CLOUDFLARE_ACCOUNT_ID", "", raising=False)
    monkeypatch.setattr(config, "GEMINI_API_KEY", "", raising=False)
    monkeypatch.setattr(config, "OPENROUTER_API_KEY", "", raising=False)
    assert config.router_enabled()
    with pytest.raises(AIRouterError, match="cloudflare_configuration"):
        ai_router.configured_models()
    monkeypatch.setattr(config, "CLOUDFLARE_ACCOUNT_ID", "account", raising=False)
    assert config.router_enabled()
    assert {item.provider for item in ai_router.configured_models()} == {"cloudflare"}
    monkeypatch.setattr(config, "CLOUDFLARE_API_TOKEN", "", raising=False)
    monkeypatch.setattr(config, "CLOUDFLARE_ACCOUNT_ID", "", raising=False)
    assert not config.router_enabled()
    assert ai_router.configured_models() == ()


def test_cloudflare_uses_account_endpoint_and_schema(monkeypatch):
    captured = {}

    class RawResponse:
        headers = {}

        def parse(self):
            return "ok"

    class Create:
        async def create(self, **kwargs):
            captured["request"] = kwargs
            return RawResponse()

    class Client:
        def __init__(self, **kwargs):
            captured["client"] = kwargs

        def with_options(self, **kwargs):
            self.chat = SimpleNamespace(
                completions=SimpleNamespace(with_raw_response=Create())
            )
            return self

    monkeypatch.setattr(config, "CLOUDFLARE_API_TOKEN", "fake", raising=False)
    monkeypatch.setattr(config, "CLOUDFLARE_ACCOUNT_ID", "account", raising=False)
    monkeypatch.setattr(ai_router, "AsyncOpenAI", Client)
    ai_router._clients.clear()
    try:
        result, _ = asyncio.run(
            ai_router._send(
                MODELS[0],
                messages=[{"role": "user", "content": "sample"}],
                response_format={
                    "type": "json_schema",
                    "json_schema": {
                        "name": "test",
                        "strict": True,
                        "schema": {"type": "object"},
                    },
                },
                temperature=0,
            )
        )
    finally:
        ai_router._clients.clear()
    assert result == "ok"
    assert captured["client"]["base_url"].endswith("/accounts/account/ai/v1")
    assert captured["request"]["model"] == MODELS[0].model
    assert captured["request"]["response_format"]["json_schema"] == {"type": "object"}
    assert captured["request"]["max_tokens"] == 2048
