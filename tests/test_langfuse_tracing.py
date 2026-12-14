from types import SimpleNamespace
from unittest.mock import Mock

from tg_vacancy_bot.llm import langfuse_tracing
from tg_vacancy_bot.llm import ai_router
import asyncio


class FakeObservation:
    def __init__(self):
        self.updates = []
        self.ended = False

    def update(self, **kwargs):
        self.updates.append(kwargs)

    def end(self):
        self.ended = True


class FakeLangfuse:
    def __init__(self):
        self.observation = FakeObservation()
        self.start_observation = Mock(return_value=self.observation)
        self.flush = Mock()


def test_router_captures_input_and_output_only_when_enabled(tmp_path, monkeypatch):
    client = FakeLangfuse()
    _enable_tracing(monkeypatch, capture_content=True)
    monkeypatch.setattr(langfuse_tracing, '_client', client)
    model = ai_router.AIModel('gemini', 'test-model', 10, 1, 1)

    async def request(*args, **kwargs):
        return (
            SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='answer'))]
            ),
            {},
        )

    router = ai_router.AIRouter((model,), request, tmp_path / 'state')
    asyncio.run(
        router.complete(
            messages=[{'role': 'user', 'content': 'question'}],
            response_format={},
            temperature=0,
        )
    )
    assert client.observation.updates[0]['input'] == [
        {'role': 'user', 'content': 'question'}
    ]
    assert client.observation.updates[1]['output'] == 'answer'


def test_router_records_provider_model_usage_and_error_without_content(
    tmp_path, monkeypatch
):
    client = FakeLangfuse()
    _enable_tracing(monkeypatch)
    monkeypatch.setattr(langfuse_tracing, '_client', client)
    model = ai_router.AIModel('gemini', 'test-model', 10, 1, 1)

    async def request(*args, **kwargs):
        return (
            SimpleNamespace(
                usage=SimpleNamespace(
                    prompt_tokens=12, completion_tokens=3, total_tokens=15
                )
            ),
            {},
        )

    router = ai_router.AIRouter((model,), request, tmp_path / 'state')
    asyncio.run(
        router.complete(
            messages=[{'role': 'user', 'content': 'private'}],
            response_format={},
            temperature=0,
        )
    )
    assert client.start_observation.call_args.kwargs['metadata']['provider'] == 'gemini'
    assert client.observation.updates[0]['usage_details']['total_tokens'] == 15
    assert 'private' not in repr(client.observation.updates)
    assert client.observation.ended


def _enable_tracing(monkeypatch, *, capture_content=False):
    monkeypatch.setattr(langfuse_tracing.config, 'LANGFUSE_ENABLED', True)
    monkeypatch.setattr(langfuse_tracing.config, 'LANGFUSE_PUBLIC_KEY', 'public')
    monkeypatch.setattr(langfuse_tracing.config, 'LANGFUSE_SECRET_KEY', 'secret')
    monkeypatch.setattr(
        langfuse_tracing.config, 'LANGFUSE_CAPTURE_CONTENT', capture_content
    )


def test_langfuse_records_metadata_and_usage_without_content(monkeypatch):
    client = FakeLangfuse()
    _enable_tracing(monkeypatch)
    monkeypatch.setattr(langfuse_tracing, '_client', client)
    observation = langfuse_tracing.start_mistral_observation(
        name='mistral-universal-analysis',
        model='mistral-model',
        attempt=1,
        input_content={'user': 'private vacancy description'},
    )

    observation.finish(
        response=SimpleNamespace(
            model='mistral-model',
            usage=SimpleNamespace(
                prompt_tokens=12, completion_tokens=8, total_tokens=20
            ),
        ),
        result_metadata={'is_vacancy': True, 'confidence': 92},
        output_content='private model output',
    )

    client.start_observation.assert_called_once_with(
        name='mistral-universal-analysis',
        as_type='generation',
        model='mistral-model',
        model_parameters={'temperature': langfuse_tracing.config.MISTRAL_TEMPERATURE},
        metadata={'provider': 'mistral', 'attempt': 1},
    )
    update = client.observation.updates[0]
    assert update['metadata']['attempt'] == 1
    assert update['metadata']['latency_ms'] >= 0
    assert update['metadata']['is_vacancy'] is True
    assert update['metadata']['confidence'] == 92
    assert update['metadata']['response_model'] == 'mistral-model'
    assert update['usage_details'] == {
        'input_tokens': 12,
        'output_tokens': 8,
        'total_tokens': 20,
    }
    assert 'private vacancy description' not in repr(client.observation.updates)
    assert 'private model output' not in repr(client.observation.updates)
    assert client.observation.ended
    langfuse_tracing.flush_langfuse()
    client.flush.assert_called_once()


def test_langfuse_content_capture_requires_explicit_opt_in(monkeypatch):
    client = FakeLangfuse()
    _enable_tracing(monkeypatch, capture_content=True)
    monkeypatch.setattr(langfuse_tracing, '_client', client)
    observation = langfuse_tracing.start_mistral_observation(
        name='mistral-analysis',
        model='mistral-model',
        attempt=2,
        input_content={'user': 'approved content'},
    )
    observation.finish(output_content='approved output')

    assert client.observation.updates[0] == {'input': {'user': 'approved content'}}
    assert client.observation.updates[1]['output'] == 'approved output'


def test_langfuse_is_disabled_without_explicit_opt_in(monkeypatch):
    _enable_tracing(monkeypatch)
    monkeypatch.setattr(langfuse_tracing.config, 'LANGFUSE_ENABLED', False)
    monkeypatch.setattr(langfuse_tracing, '_client', None)

    assert (
        langfuse_tracing.start_mistral_observation(
            name='mistral-analysis', model='mistral-model', attempt=1
        )
        is None
    )


def test_langfuse_requires_both_credentials(monkeypatch):
    _enable_tracing(monkeypatch)
    monkeypatch.setattr(langfuse_tracing.config, 'LANGFUSE_SECRET_KEY', '')
    monkeypatch.setattr(langfuse_tracing, '_credentials_warning_emitted', True)
    monkeypatch.setattr(langfuse_tracing, '_client', None)

    assert (
        langfuse_tracing.start_mistral_observation(
            name='mistral-analysis', model='mistral-model', attempt=1
        )
        is None
    )
