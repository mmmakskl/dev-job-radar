"""
LLM Analyzer для анализа текста вакансий через Mistral AI
"""

import asyncio
import json
import logging
from dotenv import load_dotenv
from openai import APIError, AsyncOpenAI

from tg_vacancy_bot import config
from tg_vacancy_bot.llm.schemas import (
    InvalidAnalysisResultError,
    validate_analysis_result,
)
from tg_vacancy_bot.llm.langfuse_tracing import start_mistral_observation
from tg_vacancy_bot.llm.response_schemas import legacy_response_format
from tg_vacancy_bot.models import VacancyAnalysis

load_dotenv()

client: AsyncOpenAI | None = None
RETRY_DELAYS = (1, 3)


def _get_client() -> AsyncOpenAI:
    """Лениво создаёт Mistral-клиент после валидации entrypoint."""
    global client
    if client is None:
        client = AsyncOpenAI(
            api_key=config.MISTRAL_API_KEY,
            base_url="https://api.mistral.ai/v1",
        )
    return client


async def analyze_text(vacancy_text: str) -> VacancyAnalysis | None:
    """
    Анализирует текст вакансии через Mistral AI API

    Args:
        vacancy_text: Текст вакансии из Telegram

    Returns:
        Проверенная VacancyAnalysis или None в случае ошибки.
    """
    if config.router_enabled():
        from tg_vacancy_bot.llm.ai_router import AIRouterError, complete_chat
        from tg_vacancy_bot.llm.universal import AnalysisUnavailable

        try:
            response = await complete_chat(
                messages=[
                    {"role": "system", "content": config.MISTRAL_SYSTEM_PROMPT},
                    {"role": "user", "content": vacancy_text},
                ],
                response_format=legacy_response_format(),
                temperature=config.MISTRAL_TEMPERATURE,
            )
            return validate_analysis_result(
                json.loads(response.choices[0].message.content or 'null')
            )
        except AIRouterError as error:
            raise AnalysisUnavailable(
                str(error), retry_after_seconds=error.retry_after_seconds
            ) from None
        except (
            InvalidAnalysisResultError,
            ValueError,
            TypeError,
            KeyError,
            IndexError,
        ):
            raise AnalysisUnavailable('invalid_response') from None

    max_attempts = config.MISTRAL_MAX_ATTEMPTS
    for attempt in range(max_attempts):
        from tg_vacancy_bot.llm.universal import _claim_daily_call

        if not _claim_daily_call(config.MISTRAL_DAILY_LIMIT):
            logging.warning('[MISTRAL] Daily quota exhausted')
            return None
        response_text = None
        observation = start_mistral_observation(
            name='mistral-legacy-analysis',
            model=config.MISTRAL_MODEL,
            attempt=attempt + 1,
            input_content={
                'system': config.MISTRAL_SYSTEM_PROMPT,
                'user': vacancy_text,
            },
        )
        try:
            response = (
                await _get_client()
                .with_options(max_retries=0)
                .chat.completions.create(
                    model=config.MISTRAL_MODEL,
                    messages=[
                        {"role": "system", "content": config.MISTRAL_SYSTEM_PROMPT},
                        {"role": "user", "content": vacancy_text},
                    ],
                    response_format=legacy_response_format(),
                    temperature=config.MISTRAL_TEMPERATURE,
                )
            )

            response_text = response.choices[0].message.content
            if not response_text:
                logging.warning("[MISTRAL] Пустой ответ от API")
                if observation:
                    observation.finish(
                        response=response,
                        result_metadata={'result': 'empty_response'},
                    )
                return None

            result = json.loads(response_text)
            analysis = validate_analysis_result(result)
            if observation:
                observation.finish(
                    response=response,
                    output_content=response_text,
                    result_metadata={
                        'is_match': analysis.is_match,
                    },
                )
            return analysis

        except (APIError, json.JSONDecodeError, InvalidAnalysisResultError) as exc:
            if observation:
                observation.finish(error=exc)
            logging.warning(
                "[MISTRAL] Ошибка попытки %d/%d (%s)",
                attempt + 1,
                max_attempts,
                type(exc).__name__,
            )
            if attempt + 1 >= max_attempts:
                logging.error("[MISTRAL] Исчерпаны попытки анализа")
                return None

            delay = RETRY_DELAYS[min(attempt, len(RETRY_DELAYS) - 1)]
            logging.info("[MISTRAL] Повтор через %d сек.", delay)
            await asyncio.sleep(delay)
        except asyncio.CancelledError as exc:
            if observation:
                observation.finish(error=exc)
            raise
        except Exception as exc:
            if observation:
                observation.finish(error=exc)
            logging.error("[MISTRAL] Непредвиденная ошибка (%s)", type(exc).__name__)
            return None

    return None
