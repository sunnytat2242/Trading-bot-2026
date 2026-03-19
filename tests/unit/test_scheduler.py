from __future__ import annotations

import sys
import types
from contextlib import contextmanager
from unittest.mock import AsyncMock, Mock, patch

import pytest

from config.settings import settings
from scripts import scheduler


@contextmanager
def _temporary_telegram_settings(*, enabled: bool, bot_token: str, chat_id: str):
    original_enabled = settings.telegram.enabled
    original_bot_token = settings.telegram.bot_token
    original_chat_id = settings.telegram.chat_id
    settings.telegram.enabled = enabled
    settings.telegram.bot_token = bot_token
    settings.telegram.chat_id = chat_id
    try:
        yield
    finally:
        settings.telegram.enabled = original_enabled
        settings.telegram.bot_token = original_bot_token
        settings.telegram.chat_id = original_chat_id


@pytest.mark.asyncio
async def test_scheduler_send_telegram_sanitizes_surrogate_text(monkeypatch):
    fake_bot = Mock()
    fake_bot.send_message = AsyncMock()
    fake_telegram = types.SimpleNamespace(Bot=Mock(return_value=fake_bot))

    monkeypatch.setitem(sys.modules, "telegram", fake_telegram)

    with _temporary_telegram_settings(enabled=True, bot_token="token", chat_id="chat"):
        await scheduler.send_telegram("\ud83d\udcca Running pre-market intelligence...")

    fake_telegram.Bot.assert_called_once_with(token="token")
    fake_bot.send_message.assert_awaited_once_with(
        chat_id="chat",
        text="📊 Running pre-market intelligence...",
    )


@pytest.mark.asyncio
async def test_scheduler_send_telegram_sanitizes_skip_log_text():
    with _temporary_telegram_settings(enabled=False, bot_token="", chat_id=""):
        with patch.object(scheduler.logger, "info") as mock_info:
            await scheduler.send_telegram("\ud83d\udcca Running pre-market intelligence...")

    mock_info.assert_called_once_with("[telegram-skip] 📊 Running pre-market intelligence...")
