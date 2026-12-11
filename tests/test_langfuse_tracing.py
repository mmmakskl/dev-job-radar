from types import SimpleNamespace
from unittest.mock import Mock

from tg_vacancy_bot.llm import langfuse_tracing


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
