"""Optional, content-minimized Langfuse observations for Mistral requests."""

from __future__ import annotations

import atexit
import logging
import threading
from time import perf_counter
from typing import Any

from tg_vacancy_bot import config

logger = logging.getLogger(__name__)
_client: Any | None = None
_client_lock = threading.Lock()
_flush_registered = False
_credentials_warning_emitted = False


class MistralObservation:
    def __init__(self, observation: Any, *, attempt: int) -> None:
        self._observation = observation
        self._attempt = attempt
        self._started_at = perf_counter()
        self._ended = False

    def finish(
        self,
        *,
        response: Any | None = None,
        error: BaseException | None = None,
        result_metadata: dict[str, Any] | None = None,
        output_content: str | None = None,
    ) -> None:
        if self._ended:
            return
        self._ended = True
        metadata: dict[str, Any] = {
            'attempt': self._attempt,
            'latency_ms': round((perf_counter() - self._started_at) * 1000, 2),
        }
        if result_metadata:
            metadata.update(result_metadata)
        updates: dict[str, Any] = {'metadata': metadata}
        usage = getattr(response, 'usage', None)
        if usage is not None:
            usage_details = {
                key: value
                for key, value in {
                    'input_tokens': getattr(usage, 'prompt_tokens', None),
                    'output_tokens': getattr(usage, 'completion_tokens', None),
                    'total_tokens': getattr(usage, 'total_tokens', None),
                }.items()
                if isinstance(value, int) and value >= 0
            }
            if usage_details:
                updates['usage_details'] = usage_details
        response_model = getattr(response, 'model', None)
        if isinstance(response_model, str):
            metadata['response_model'] = response_model
        if error is not None:
            updates['level'] = 'ERROR'
            updates['status_message'] = type(error).__name__
            status_code = getattr(error, 'status_code', None)
            if isinstance(status_code, int):
                metadata['status_code'] = status_code
        if config.LANGFUSE_CAPTURE_CONTENT:
            updates['output'] = output_content
        try:
            self._observation.update(**updates)
        except Exception as exc:
            logger.warning(
                'Langfuse observation update failed (%s)', type(exc).__name__
            )
        try:
            self._observation.end()
        except Exception as exc:
            logger.warning('Langfuse observation end failed (%s)', type(exc).__name__)


def _get_client() -> Any | None:
    global _client, _flush_registered
    if (
        not config.LANGFUSE_ENABLED
        or not config.LANGFUSE_PUBLIC_KEY
        or not config.LANGFUSE_SECRET_KEY
    ):
        return None
    with _client_lock:
        if _client is not None:
            return _client
        try:
            from langfuse import Langfuse

            _client = Langfuse(
                public_key=config.LANGFUSE_PUBLIC_KEY,
                secret_key=config.LANGFUSE_SECRET_KEY,
                base_url=config.LANGFUSE_BASE_URL,
            )
        except Exception as exc:
            logger.warning(
                'Langfuse client initialization failed (%s)', type(exc).__name__
            )
            return None
        if not _flush_registered:
            atexit.register(flush_langfuse)
            _flush_registered = True
        return _client


def start_mistral_observation(
    *,
    name: str,
    model: str,
    attempt: int,
    input_content: dict[str, str] | None = None,
    provider: str = 'mistral',
    temperature: float | None = None,
) -> MistralObservation | None:
    global _credentials_warning_emitted
    if not config.LANGFUSE_ENABLED:
        return None
    if not config.LANGFUSE_PUBLIC_KEY or not config.LANGFUSE_SECRET_KEY:
        if not _credentials_warning_emitted:
            logger.warning(
                'Langfuse tracing enabled but both public and secret keys are required'
            )
            _credentials_warning_emitted = True
        return None
    langfuse = _get_client()
    if langfuse is None:
        return None
    try:
        observation = langfuse.start_observation(
            name=name,
            as_type='generation',
            model=model,
            model_parameters={
                'temperature': (
                    config.MISTRAL_TEMPERATURE if temperature is None else temperature
                )
            },
            metadata={'provider': provider, 'attempt': attempt},
        )
        if config.LANGFUSE_CAPTURE_CONTENT and input_content is not None:
            observation.update(input=input_content)
        return MistralObservation(observation, attempt=attempt)
    except Exception as exc:
        logger.warning('Langfuse observation start failed (%s)', type(exc).__name__)
        return None


def flush_langfuse() -> None:
    if _client is None:
        return
    try:
        _client.flush()
    except Exception as exc:
        logger.warning('Langfuse flush failed (%s)', type(exc).__name__)
