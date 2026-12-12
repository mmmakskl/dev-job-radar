import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tg_vacancy_bot.llm import mistral
from tg_vacancy_bot.llm.response_schemas import legacy_response_format
from tg_vacancy_bot.llm.schemas import (
    InvalidAnalysisResultError,
    validate_analysis_result,
)
from tg_vacancy_bot.models import NOT_SPECIFIED


@pytest.fixture(autouse=True)
def disable_external_langfuse(monkeypatch):
    from tg_vacancy_bot import config

    monkeypatch.setattr(config, 'LANGFUSE_ENABLED', False)


def valid_payload(**overrides) -> dict:
    payload = {
        "is_match": True,
        "title": "Senior Go Developer",
        "company": "Acme",
        "grade_from": "Senior",
        "grade_to": "Senior",
        "responsibility_level": None,
        "primary_roles": ["Backend"],
        "specializations": ["Microservices"],
        "product_domain": "FinTech",
        "experience_from": 4,
        "work_format": "Remote",
        "country": None,
        "city": None,
        "hiring_geography": "Worldwide",
        "relocation": "Нет",
        "employment_type": "Full-time",
        "salary_from": 3000,
        "salary_to": 4500,
        "currency": "USD",
        "salary_period": "Month",
        "primary_language": "Go",
        "required_stack": ["golang", "postgres"],
        "preferred_stack": ["k8s"],
        "vacancy_language": "Русский",
        "contact": "@recruiter",
        "apply_link": "https://example.com/apply",
        "summary": "Разработка Go-сервисов.",
        "responsibilities": "Разрабатывать сервисы.",
        "requirements": "Опыт с Go.",
        "additional_conditions": None,
    }
    payload.update(overrides)
    return payload


def test_legacy_analysis_uses_router_when_new_provider_is_configured(
    monkeypatch,
) -> None:
    from tg_vacancy_bot import config
    from tg_vacancy_bot.llm import ai_router, universal

    monkeypatch.setattr(config, 'router_enabled', lambda: True, raising=False)
    routed = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=json.dumps(valid_payload()))
                )
            ]
        )
    )
    monkeypatch.setattr(ai_router, 'complete_chat', routed)
    monkeypatch.setattr(
        universal,
        '_claim_daily_call',
        lambda _limit: pytest.fail('Mistral quota must not apply'),
    )
    result = asyncio.run(mistral.analyze_text('Synthetic Go vacancy'))
    assert result is not None and result.is_match
    routed.assert_awaited_once()


def test_valid_analysis_result_passes_and_normalizes() -> None:
    result = validate_analysis_result(valid_payload())

    assert result.company == "Acme"
    assert result.required_stack == ["Go", "PostgreSQL"]
    assert result.preferred_stack == ["Kubernetes"]
    assert result.primary_roles == ["Backend"]


def test_primary_roles_objects_are_rejected() -> None:
    with pytest.raises(InvalidAnalysisResultError, match="field=primary_roles"):
        validate_analysis_result(valid_payload(primary_roles=[{"role": "Backend"}]))


def test_legacy_response_schema_requires_string_roles_and_exact_fields() -> None:
    response_format = legacy_response_format()
    schema = response_format["json_schema"]["schema"]

    assert response_format["type"] == "json_schema"
    assert response_format["json_schema"]["strict"] is True
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(valid_payload())
    assert schema["properties"]["primary_roles"] == {
        "type": "array",
        "items": {"type": "string"},
    }


def test_missing_company_or_contact_uses_not_specified() -> None:
    result = validate_analysis_result(valid_payload(company=None, contact=None))

    assert result.company == NOT_SPECIFIED
    assert result.contact == NOT_SPECIFIED


def test_text_fields_accept_string_lists_from_llm() -> None:
    result = validate_analysis_result(
        valid_payload(
            responsibilities=["Разрабатывать сервисы", "Поддерживать API"],
            requirements=["Go", "PostgreSQL"],
            additional_conditions=[],
        )
    )

    assert result.responsibilities == "Разрабатывать сервисы; Поддерживать API"
    assert result.requirements == "Go; PostgreSQL"
    assert result.additional_conditions == NOT_SPECIFIED


def test_text_fields_accept_simple_objects_from_llm() -> None:
    result = validate_analysis_result(
        valid_payload(
            contact={
                "telegram": "@recruiter",
                "email": "hr@example.com",
                "phones": ["+79990000000", "+79991111111"],
            }
        )
    )

    assert result.contact == (
        "telegram: @recruiter; "
        "email: hr@example.com; "
        "phones: +79990000000, +79991111111"
    )


def test_missing_is_match_is_rejected() -> None:
    data = valid_payload()
    data.pop("is_match")

    with pytest.raises(InvalidAnalysisResultError):
        validate_analysis_result(data)


def test_string_is_match_is_rejected() -> None:
    with pytest.raises(InvalidAnalysisResultError) as exc_info:
        validate_analysis_result(valid_payload(is_match="true"))

    message = str(exc_info.value)
    assert "field=is_match" in message
    assert "actual_type=str" in message
    assert 'actual_preview="true"' in message


def test_additional_field_is_rejected() -> None:
    with pytest.raises(InvalidAnalysisResultError):
        validate_analysis_result(valid_payload(unexpected="value"))


def test_invalid_field_error_includes_actual_type_and_preview() -> None:
    with pytest.raises(InvalidAnalysisResultError) as exc_info:
        validate_analysis_result(valid_payload(experience_from={"years": 4}))

    message = str(exc_info.value)
    assert "field=experience_from" in message
    assert "expected=number | null" in message
    assert "actual_type=object" in message
    assert 'actual_preview={"years": 4}' in message


def test_garbage_json_does_not_crash_analyzer(monkeypatch) -> None:
    from tg_vacancy_bot.llm import universal

    class FakeCompletions:
        def __init__(self) -> None:
            self.calls = 0

        async def create(self, **_kwargs):
            self.calls += 1
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content="{garbage"))]
            )

    completions = FakeCompletions()
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    fake_client.with_options = lambda **_kwargs: fake_client
    delays = []

    async def fake_sleep(delay: int) -> None:
        delays.append(delay)

    monkeypatch.setattr(mistral, "client", fake_client)
    monkeypatch.setattr(universal, '_claim_daily_call', lambda _limit: True)
    monkeypatch.setattr(mistral.asyncio, "sleep", fake_sleep)

    result = asyncio.run(mistral.analyze_text("Go vacancy"))

    assert result is None
    assert completions.calls == 2
    assert delays == [1]


def test_invalid_json_schema_uses_bounded_retry(monkeypatch) -> None:
    from tg_vacancy_bot.llm import universal

    class FakeCompletions:
        def __init__(self) -> None:
            self.calls = 0

        async def create(self, **_kwargs):
            self.calls += 1
            return SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content='{"is_match": "true"}')
                    )
                ]
            )

    completions = FakeCompletions()
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    fake_client.with_options = lambda **_kwargs: fake_client
    monkeypatch.setattr(mistral, "client", fake_client)
    monkeypatch.setattr(universal, '_claim_daily_call', lambda _limit: True)

    async def no_delay(_delay: int) -> None:
        return None

    monkeypatch.setattr(mistral.asyncio, "sleep", no_delay)

    assert asyncio.run(mistral.analyze_text("Go vacancy")) is None
    assert completions.calls == 2


def test_legacy_analyzer_passes_schema_to_api(monkeypatch) -> None:
    from tg_vacancy_bot.llm import universal

    class FakeCompletions:
        def __init__(self) -> None:
            self.requests = []

        async def create(self, **kwargs):
            self.requests.append(kwargs)
            self.response = SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content=json.dumps(valid_payload()))
                    )
                ]
            )
            return self.response

    completions = FakeCompletions()
    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    fake_client.with_options = lambda **_kwargs: fake_client
    monkeypatch.setattr(mistral, "client", fake_client)
    monkeypatch.setattr(universal, "_claim_daily_call", lambda _limit: True)
    observation = Mock()
    start_observation = Mock(return_value=observation)
    monkeypatch.setattr(mistral, 'start_mistral_observation', start_observation)

    result = asyncio.run(mistral.analyze_text("Go vacancy"))

    assert result.primary_roles == ["Backend"]
    assert len(completions.requests) == 1
    assert completions.requests[0]["response_format"] == legacy_response_format()
    observation.finish.assert_called_once()


def test_legacy_analysis_respects_shared_daily_quota(monkeypatch) -> None:
    from tg_vacancy_bot.llm import universal

    class FakeCompletions:
        def __init__(self) -> None:
            self.calls = 0

        async def create(self, **_kwargs):
            self.calls += 1
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{}'))]
            )

    completions = FakeCompletions()
    monkeypatch.setattr(
        mistral,
        'client',
        SimpleNamespace(chat=SimpleNamespace(completions=completions)),
    )
    monkeypatch.setattr(universal, '_claim_daily_call', lambda _limit: False)

    assert asyncio.run(mistral.analyze_text('Go vacancy')) is None
    assert completions.calls == 0
