import json
import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from tg_vacancy_bot.llm.universal import (
    PROMPT_VERSION,
    SCHEMA_VERSION,
    _catalog_prompt,
    _validate,
)
from tg_vacancy_bot.candidate_catalog import CATALOG
from tg_vacancy_bot.llm.response_schemas import universal_response_format
from tg_vacancy_bot.pipeline.prefilter import universal_prefilter

CASES = json.loads(
    (Path(__file__).parent / 'fixtures' / 'universal_cases.json').read_text()
)


@pytest.fixture(autouse=True)
def disable_external_langfuse(monkeypatch):
    from tg_vacancy_bot import config

    monkeypatch.setattr(config, 'LANGFUSE_ENABLED', False)


def _payload():
    from tg_vacancy_bot.llm.schemas import EXPECTED_FIELDS

    analysis = {key: None for key in EXPECTED_FIELDS}
    analysis.update(
        is_match=True,
        primary_roles=[],
        specializations=[],
        required_stack=[],
        preferred_stack=[],
    )
    return {
        'schema_version': SCHEMA_VERSION,
        'prompt_version': PROMPT_VERSION,
        'is_vacancy': True,
        'classifications': [
            {
                'direction_id': 'development',
                'specialization_id': 'backend',
                'role_id': 'backend_developer',
                'confidence': 90,
            }
        ],
        'analysis': analysis,
        'confidence': 90,
        'reason_code': 'vacancy_match',
        'needs_review': False,
    }


def test_compact_prompt_contains_every_catalog_role():
    prompt = _catalog_prompt(CATALOG)
    assert len(prompt) < 13_000
    assert all(
        role['id'] in prompt and role['label'] in prompt
        for direction in CATALOG['directions']
        for specialization in direction['specializations']
        for role in specialization['roles']
    )


def test_universal_contract_and_versions_are_strict():
    result = _validate(_payload())
    assert result.analysis.is_match is True
    invalid = _payload()
    invalid['prompt_version'] = 'old'
    with pytest.raises(ValueError, match='unsupported_analysis_version'):
        _validate(invalid)


def test_universal_contract_rejects_unknown_catalog_role():
    payload = _payload()
    payload['classifications'][0]['role_id'] = 'unknown_role'
    with pytest.raises(ValueError, match='unknown_or_duplicate_role'):
        _validate(payload)


def test_universal_contract_canonicalizes_unique_catalog_role_path():
    payload = _payload()
    payload['classifications'][0]['direction_id'] = 'wrong_direction'
    payload['classifications'][0]['specialization_id'] = 'wrong_specialization'

    result = _validate(payload)

    assert result.classifications[0]['direction_id'] == 'development'
    assert result.classifications[0]['specialization_id'] == 'backend'


def test_universal_contract_rejects_duplicate_after_role_path_correction():
    payload = _payload()
    payload['classifications'].append(
        {
            **payload['classifications'][0],
            'direction_id': 'wrong_direction',
            'specialization_id': 'wrong_specialization',
        }
    )

    with pytest.raises(ValueError, match='unknown_or_duplicate_role'):
        _validate(payload)


def test_universal_contract_rejects_object_primary_roles():
    payload = _payload()
    payload['analysis']['primary_roles'] = [{'role_id': 'backend_developer'}]
    with pytest.raises(ValueError, match='primary_roles'):
        _validate(payload)


def test_universal_response_schema_separates_roles_and_classifications():
    response_format = universal_response_format(SCHEMA_VERSION, PROMPT_VERSION)
    schema = response_format['json_schema']['schema']
    analysis = schema['properties']['analysis']
    classification = schema['properties']['classifications']['items']

    assert response_format['type'] == 'json_schema'
    assert response_format['json_schema']['strict'] is True
    assert schema['additionalProperties'] is False
    assert analysis['additionalProperties'] is False
    assert classification['additionalProperties'] is False
    assert set(schema['required']) == set(schema['properties'])
    assert set(analysis['required']) == set(analysis['properties'])
    assert set(classification['required']) == set(classification['properties'])
    assert analysis['properties']['primary_roles'] == {
        'type': 'array',
        'items': {'type': 'string'},
        'maxItems': 0,
    }
    assert classification['properties']['role_id'] == {'type': 'string'}
    assert schema['properties']['schema_version']['enum'] == [SCHEMA_VERSION]
    assert schema['properties']['prompt_version']['enum'] == [PROMPT_VERSION]


def test_labeled_prefilter_report(capsys):
    false_positive = []
    false_negative = []
    for case in CASES:
        actual = universal_prefilter(case['text'])
        if actual and not case['expected']:
            false_positive.append(case['id'])
        if not actual and case['expected']:
            false_negative.append(case['id'])
    print(f'prefilter FP={false_positive}; FN={false_negative}')
    report = capsys.readouterr().out
    assert 'FP=' in report and 'FN=' in report
    assert not false_negative
    assert 'resume' not in false_positive
    assert 'course_ad' not in false_positive


def test_universal_analyzer_uses_one_sdk_attempt(monkeypatch, tmp_path):
    from tg_vacancy_bot.llm import mistral
    from tg_vacancy_bot.llm import universal

    monkeypatch.setattr(universal.config, 'DATA_DIR', str(tmp_path))
    create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content=json.dumps(_payload())))
            ]
        )
    )
    configured = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    client = SimpleNamespace(with_options=Mock(return_value=configured))
    monkeypatch.setattr(mistral, '_get_client', lambda: client)
    monkeypatch.setattr(universal, '_claim_daily_call', lambda _limit: True)
    observation = Mock()
    start_observation = Mock(return_value=observation)
    monkeypatch.setattr(universal, 'start_mistral_observation', start_observation)

    result = asyncio.run(universal.analyze_universal_text('Hiring backend developer'))

    assert result.analysis.is_match
    assert create.await_count == 1
    start_observation.assert_called_once()
    observation.finish.assert_called_once_with(
        response=create.return_value,
        output_content=json.dumps(_payload()),
        result_metadata={
            'is_vacancy': True,
            'confidence': 90,
            'reason_code': 'vacancy_match',
        },
    )
    client.with_options.assert_called_once_with(max_retries=0)
    assert create.await_args.kwargs['response_format'] == universal_response_format(
        SCHEMA_VERSION, PROMPT_VERSION
    )


def test_universal_analyzer_uses_free_router_when_configured(monkeypatch):
    from tg_vacancy_bot import config
    from tg_vacancy_bot.llm import ai_router, universal

    monkeypatch.setattr(config, 'router_enabled', lambda: True, raising=False)
    routed = AsyncMock(
        return_value=SimpleNamespace(
            choices=[
                SimpleNamespace(message=SimpleNamespace(content=json.dumps(_payload())))
            ]
        )
    )
    monkeypatch.setattr(ai_router, 'complete_chat', routed)
    monkeypatch.setattr(
        universal,
        '_claim_daily_call',
        lambda _limit: pytest.fail('Mistral quota is not used for free providers'),
    )

    result = asyncio.run(universal.analyze_universal_text('Synthetic vacancy'))

    assert result.analysis.is_match is True
    routed.assert_awaited_once()
    assert routed.await_args.kwargs['response_format'] == universal_response_format(
        SCHEMA_VERSION, PROMPT_VERSION
    )


def test_router_exhaustion_keeps_analysis_incomplete(monkeypatch):
    from tg_vacancy_bot import config
    from tg_vacancy_bot.llm import ai_router, universal

    monkeypatch.setattr(config, 'router_enabled', lambda: True, raising=False)
    monkeypatch.setattr(
        ai_router,
        'complete_chat',
        AsyncMock(
            side_effect=ai_router.AIRouterError(
                'all_models_limited', retry_after_seconds=120
            )
        ),
    )
    with pytest.raises(universal.AnalysisUnavailable) as error:
        asyncio.run(universal.analyze_universal_text('Synthetic vacancy'))
    assert error.value.retry_after_seconds == 120


def test_router_retries_one_invalid_decision_with_same_input(monkeypatch):
    from tg_vacancy_bot import config
    from tg_vacancy_bot.llm import ai_router, universal

    monkeypatch.setattr(config, 'router_enabled', lambda: True, raising=False)
    invalid = _payload()
    invalid['classifications'][0]['role_id'] = 'unknown_role'
    routed = AsyncMock(
        side_effect=[
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content=json.dumps(invalid))
                    )
                ]
            ),
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content=json.dumps(_payload()))
                    )
                ]
            ),
        ]
    )
    monkeypatch.setattr(ai_router, 'complete_chat', routed)

    result = asyncio.run(universal.analyze_universal_text('Synthetic vacancy'))

    assert result.analysis.is_match is True
    assert routed.await_count == 2
    assert (
        routed.await_args_list[0].kwargs['messages'][1]
        == routed.await_args_list[1].kwargs['messages'][1]
    )
    assert (
        'exact catalog role'
        in routed.await_args_list[1].kwargs['messages'][0]['content']
    )


def test_router_stops_after_two_invalid_decisions(monkeypatch):
    from tg_vacancy_bot import config
    from tg_vacancy_bot.llm import ai_router, universal

    monkeypatch.setattr(config, 'router_enabled', lambda: True, raising=False)
    routed = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='not json'))]
        )
    )
    monkeypatch.setattr(ai_router, 'complete_chat', routed)

    with pytest.raises(universal.AnalysisUnavailable, match='invalid_response'):
        asyncio.run(universal.analyze_universal_text('Synthetic vacancy'))
    assert routed.await_count == 2


def test_universal_analyzer_retries_transient_api_error(monkeypatch, tmp_path):
    from tg_vacancy_bot.llm import mistral
    from tg_vacancy_bot.llm import universal

    monkeypatch.setattr(universal.config, 'DATA_DIR', str(tmp_path))
    create = AsyncMock(
        side_effect=[
            TimeoutError(),
            SimpleNamespace(
                choices=[
                    SimpleNamespace(
                        message=SimpleNamespace(content=json.dumps(_payload()))
                    )
                ]
            ),
        ]
    )
    configured = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    monkeypatch.setattr(
        mistral,
        '_get_client',
        lambda: SimpleNamespace(with_options=Mock(return_value=configured)),
    )
    calls = []
    monkeypatch.setattr(
        universal, '_claim_daily_call', lambda _limit: calls.append(1) or True
    )
    monkeypatch.setattr(universal.asyncio, 'sleep', AsyncMock())

    result = asyncio.run(universal.analyze_universal_text('Hiring backend developer'))

    assert result.analysis.is_match
    assert create.await_count == 2
    assert len(calls) == 2


def test_universal_rate_limit_persists_retry_after_without_burst_retry(
    monkeypatch, tmp_path
):
    from tg_vacancy_bot.llm import mistral
    from tg_vacancy_bot.llm import universal

    monkeypatch.setattr(universal.config, 'DATA_DIR', str(tmp_path))
    error = RuntimeError('rate limited')
    error.status_code = 429
    error.response = SimpleNamespace(headers={'retry-after': '90'})
    create = AsyncMock(side_effect=error)
    configured = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    monkeypatch.setattr(
        mistral,
        '_get_client',
        lambda: SimpleNamespace(with_options=Mock(return_value=configured)),
    )
    monkeypatch.setattr(universal, '_claim_daily_call', lambda _limit: True)

    with pytest.raises(
        universal.AnalysisUnavailable, match='api_RuntimeError'
    ) as error:
        asyncio.run(universal.analyze_universal_text('Hiring backend developer'))

    assert create.await_count == 1
    assert 89 <= error.value.retry_after_seconds <= 90
    assert universal.mistral_cooldown_remaining() > 0

    with pytest.raises(universal.AnalysisUnavailable, match='api_rate_limit_cooldown'):
        asyncio.run(universal.analyze_universal_text('Another vacancy'))
    assert create.await_count == 1


def test_universal_rate_limit_uses_bounded_fallback_cooldown(monkeypatch, tmp_path):
    from tg_vacancy_bot.llm import mistral
    from tg_vacancy_bot.llm import universal

    monkeypatch.setattr(universal.config, 'DATA_DIR', str(tmp_path))
    error = RuntimeError('rate limited')
    error.status_code = 429
    configured = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock(side_effect=error))
        )
    )
    monkeypatch.setattr(
        mistral,
        '_get_client',
        lambda: SimpleNamespace(with_options=Mock(return_value=configured)),
    )

    with pytest.raises(universal.AnalysisUnavailable) as unavailable:
        asyncio.run(universal.analyze_universal_text('Hiring backend developer'))
    assert 59 <= unavailable.value.retry_after_seconds <= 60


def test_universal_payment_required_uses_bounded_fallback_cooldown(
    monkeypatch, tmp_path
):
    from tg_vacancy_bot.llm import mistral
    from tg_vacancy_bot.llm import universal

    monkeypatch.setattr(universal.config, 'DATA_DIR', str(tmp_path))
    error = RuntimeError('payment required')
    error.status_code = 402
    configured = SimpleNamespace(
        chat=SimpleNamespace(
            completions=SimpleNamespace(create=AsyncMock(side_effect=error))
        )
    )
    monkeypatch.setattr(
        mistral,
        '_get_client',
        lambda: SimpleNamespace(with_options=Mock(return_value=configured)),
    )

    with pytest.raises(
        universal.AnalysisUnavailable, match='api_payment_required'
    ) as unavailable:
        asyncio.run(universal.analyze_universal_text('Hiring backend developer'))
    assert 59 <= unavailable.value.retry_after_seconds <= 60
    assert universal.mistral_cooldown_remaining() > 0


def test_universal_analyzer_does_not_retry_invalid_response(monkeypatch, tmp_path):
    from tg_vacancy_bot.llm import mistral
    from tg_vacancy_bot.llm import universal

    monkeypatch.setattr(universal.config, 'DATA_DIR', str(tmp_path))
    create = AsyncMock(
        return_value=SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content='not json'))]
        )
    )
    configured = SimpleNamespace(
        chat=SimpleNamespace(completions=SimpleNamespace(create=create))
    )
    monkeypatch.setattr(
        mistral,
        '_get_client',
        lambda: SimpleNamespace(with_options=Mock(return_value=configured)),
    )
    monkeypatch.setattr(universal, '_claim_daily_call', lambda _limit: True)

    with pytest.raises(universal.AnalysisUnavailable, match='invalid_response'):
        asyncio.run(universal.analyze_universal_text('Hiring backend developer'))
    assert create.await_count == 1


def test_quota_exhaustion_fails_closed_before_api(monkeypatch, tmp_path):
    from tg_vacancy_bot.llm import universal

    monkeypatch.setattr(universal.config, 'DATA_DIR', str(tmp_path))
    monkeypatch.setattr(universal, '_claim_daily_call', lambda _limit: False)
    with pytest.raises(universal.AnalysisUnavailable, match='daily_limit'):
        asyncio.run(universal.analyze_universal_text('Hiring backend developer'))
    assert universal.mistral_cooldown_remaining() > 0


def test_training_benefits_do_not_hide_genuine_vacancies():
    assert universal_prefilter(
        'Ищем Go разработчика. Требования: Go, PostgreSQL. Оплачиваем обучение и курсы.'
    )
    assert universal_prefilter(
        'Hiring backend developer. Required Go. Paid courses and webinars provided.'
    )
    assert not universal_prefilter(
        'Записывайтесь на курс Go developer. Вебинар и скидка.'
    )


def test_role_title_vacancy_with_training_benefits_reaches_classifier():
    assert universal_prefilter(
        'Go Developer\nТребования: Go, PostgreSQL\nОплачиваем курсы'
    )
    assert universal_prefilter(
        'Backend engineer. Requirements: Python. Training courses provided.'
    )
    assert not universal_prefilter('Курс QA automation engineer: изучаем Python с нуля')
