from __future__ import annotations

import sys
import types
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import AsyncMock, Mock, patch

import pytest

from config.settings import settings
from core.clock import ET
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


def test_find_active_trading_runtime_pid_prefers_runtime_state(monkeypatch):
    monkeypatch.setattr(
        scheduler,
        "read_runtime_state",
        lambda: {"pid": 43210, "status": "ready"},
    )
    monkeypatch.setattr(scheduler, "_is_pid_running", lambda pid: pid == 43210)
    monkeypatch.setattr(scheduler, "_looks_like_run_paper_process", lambda pid: pid == 43210)
    monkeypatch.setattr(scheduler, "_read_pid_from_lock_file", lambda: 99999)

    assert scheduler._find_active_trading_runtime_pid() == 43210


def test_find_active_trading_runtime_pid_falls_back_to_lock_file(monkeypatch):
    monkeypatch.setattr(scheduler, "read_runtime_state", lambda: None)
    monkeypatch.setattr(scheduler, "_looks_like_run_paper_process", lambda pid: pid == 24680)
    monkeypatch.setattr(scheduler, "_read_pid_from_lock_file", lambda: 24680)

    assert scheduler._find_active_trading_runtime_pid() == 24680


def test_find_active_trading_runtime_pid_rejects_non_run_paper_process(monkeypatch):
    monkeypatch.setattr(
        scheduler,
        "read_runtime_state",
        lambda: {"pid": 43210, "status": "ready"},
    )
    monkeypatch.setattr(scheduler, "_is_pid_running", lambda pid: True)
    monkeypatch.setattr(scheduler, "_looks_like_run_paper_process", lambda pid: False)
    monkeypatch.setattr(scheduler, "_read_pid_from_lock_file", lambda: None)

    assert scheduler._find_active_trading_runtime_pid() is None


@pytest.mark.asyncio
async def test_launch_trading_bot_adopts_existing_runtime(monkeypatch):
    monkeypatch.setattr(scheduler, "_find_active_trading_runtime_pid", lambda **_: 55555)
    popen_mock = Mock()
    monkeypatch.setattr(scheduler.subprocess, "Popen", popen_mock)

    proc = await scheduler.launch_trading_bot()

    assert proc.pid == 55555
    assert isinstance(proc, scheduler._AdoptedProcessHandle)
    popen_mock.assert_not_called()


def test_adopted_process_handle_poll_wait_and_terminate(monkeypatch):
    proc = scheduler._AdoptedProcessHandle(77777)
    running = {"value": True}

    monkeypatch.setattr(scheduler, "_is_pid_running", lambda pid: running["value"])

    assert proc.poll() is None

    def fake_kill(pid, sig):
        running["value"] = False

    monkeypatch.setattr(scheduler.os, "kill", fake_kill)
    proc.terminate()

    assert proc.wait(timeout=0.5) == 0


def test_adopt_existing_runtime_returns_handle(monkeypatch):
    monkeypatch.setattr(scheduler, "_find_active_trading_runtime_pid", lambda **_: 88888)

    proc = scheduler._adopt_existing_runtime()

    assert isinstance(proc, scheduler._AdoptedProcessHandle)
    assert proc.pid == 88888


@pytest.mark.asyncio
async def test_launch_index_reaction_engine_adopts_existing_runtime(monkeypatch):
    monkeypatch.setattr(scheduler, "_find_active_index_reaction_pid", lambda **_: 66666)
    popen_mock = Mock()
    monkeypatch.setattr(scheduler.subprocess, "Popen", popen_mock)

    proc = await scheduler.launch_index_reaction_engine()

    assert proc.pid == 66666
    assert isinstance(proc, scheduler._AdoptedProcessHandle)
    popen_mock.assert_not_called()


def test_resolve_trading_launch_time_returns_now_during_market_hours(monkeypatch):
    now_et = datetime(2026, 3, 19, 15, 45, tzinfo=ET)
    monkeypatch.setattr(scheduler.market_clock, "is_trading_day", lambda d: True)
    monkeypatch.setattr(
        scheduler.market_clock,
        "next_market_open",
        lambda now=None: datetime(2026, 3, 20, 9, 30, tzinfo=ET),
    )

    launch_time = scheduler._resolve_trading_launch_time(now_et)

    assert launch_time == now_et


def test_resolve_trading_launch_time_returns_today_buffer_before_open(monkeypatch):
    now_et = datetime(2026, 3, 19, 8, 10, tzinfo=ET)
    monkeypatch.setattr(scheduler.market_clock, "is_trading_day", lambda d: True)
    monkeypatch.setattr(
        scheduler.market_clock,
        "next_market_open",
        lambda now=None: datetime(2026, 3, 19, 9, 30, tzinfo=ET),
    )

    launch_time = scheduler._resolve_trading_launch_time(now_et)

    assert launch_time == datetime(2026, 3, 19, 9, 25, tzinfo=ET)
