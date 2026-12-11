"""Telegram menu button uses the bot's default private-chat slot."""

import asyncio
from io import BytesIO
from urllib.error import HTTPError
from unittest.mock import AsyncMock

import pytest

from tg_vacancy_bot.telegram.bot_api import BotApiConflict, TelegramBotApi


def test_set_chat_menu_button_uses_default_chat_scope():
    api = TelegramBotApi('test-token')
    api._call = AsyncMock(return_value=True)
    button = {
        'type': 'web_app',
        'text': 'Открыть приложение',
        'web_app': {'url': 'https://example.com/miniapp/'},
    }

    asyncio.run(api.set_chat_menu_button(button))

    api._call.assert_awaited_once_with('setChatMenuButton', {'menu_button': button}, 20)


def test_http_409_is_reported_as_a_bot_api_conflict(monkeypatch):
    api = TelegramBotApi('test-token')

    def conflict(*_args, **_kwargs):
        raise HTTPError('https://api.telegram.org/test', 409, 'Conflict', {}, None)

    monkeypatch.setattr('tg_vacancy_bot.telegram.bot_api.urlopen', conflict)

    with pytest.raises(BotApiConflict, match='409') as error:
        api._call_sync('getUpdates', {'timeout': 25}, 35)

    assert 'test-token' not in str(error.value)


def test_bot_api_json_409_is_reported_as_a_conflict(monkeypatch):
    api = TelegramBotApi('test-token')

    class Response(BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            self.close()

    monkeypatch.setattr(
        'tg_vacancy_bot.telegram.bot_api.urlopen',
        lambda *_args, **_kwargs: Response(b'{"ok":false,"error_code":409}'),
    )

    with pytest.raises(BotApiConflict, match='409'):
        api._call_sync('getUpdates', {'timeout': 25}, 35)
