"""
Unit tests for main_loop shutdown fix.

Verifies that main_loop exits cleanly when _shutdown_called is set,
preventing the "Database pool not initialized" infinite retry loop
that occurred when SIGTERM fired shutdown() concurrently.
"""

import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent))


# ── Helpers ────────────────────────────────────────────────────


def _make_run_paper_module():
    """Import run_paper with all heavy deps mocked out."""
    mocks = {
        "ib_insync": MagicMock(),
        "alpaca_trade_api": MagicMock(),
    }
    with patch.dict("sys.modules", mocks):
        import importlib

        import scripts.run_paper as rp

        importlib.reload(rp)
    return rp


# ── Tests ──────────────────────────────────────────────────────


class TestMainLoopShutdownFlag:
    """main_loop must exit when _shutdown_called is True."""

    @pytest.mark.asyncio
    async def test_exits_immediately_when_shutdown_set(self):
        """If _shutdown_called is already True, main_loop returns without doing any work."""
        import scripts.run_paper as rp

        # Patch the flag and all side-effectful globals
        with (
            patch.object(rp, "_shutdown_called", True),
            patch.object(rp, "market_clock", MagicMock()) as mock_clock,
        ):
            mock_clock.is_market_open.return_value = False
            mock_clock.is_pre_market.return_value = False

            await asyncio.wait_for(rp.main_loop(), timeout=2.0)

            # market_clock should never have been consulted
            mock_clock.is_market_open.assert_not_called()

    @pytest.mark.asyncio
    async def test_exits_after_exception_when_shutdown_set_during_sleep(self):
        """
        When an exception is caught, _shutdown_called becomes True during the
        retry sleep, the loop must break instead of retrying.
        """
        import scripts.run_paper as rp

        call_count = 0

        async def raise_once(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            raise RuntimeError("Database pool not initialized")

        mock_clock = MagicMock()
        mock_clock.is_market_open.return_value = True
        mock_clock.is_tradeable.return_value = True
        mock_clock.is_first_n_minutes.return_value = False
        mock_clock.is_last_n_minutes.return_value = False

        async def sleep_then_shutdown(_duration):
            # Simulate shutdown firing during the 30s retry sleep
            rp._shutdown_called = True

        rp._shutdown_called = False
        with (
            patch.object(rp, "market_clock", mock_clock),
            patch.object(rp, "_run_full_scan_cycle", raise_once),
            patch("scripts.run_paper.asyncio.sleep", side_effect=sleep_then_shutdown),
        ):
            # Without the fix this would loop forever; with the fix it must return
            await asyncio.wait_for(rp.main_loop(), timeout=2.0)

        # Scan called once, then loop stopped after sleep set the flag
        assert call_count == 1

    @pytest.mark.asyncio
    async def test_normal_loop_runs_when_not_shutdown(self):
        """Sanity: when _shutdown_called is False the loop does run work."""
        import scripts.run_paper as rp

        call_count = 0

        async def scan_and_flip(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            # After first call, trigger shutdown so the loop exits
            import scripts.run_paper as _rp

            _rp._shutdown_called = True

        mock_clock = MagicMock()
        mock_clock.is_market_open.return_value = True
        mock_clock.is_tradeable.return_value = True
        mock_clock.is_first_n_minutes.return_value = False
        mock_clock.is_last_n_minutes.return_value = False

        with (
            patch.object(rp, "_shutdown_called", False),
            patch.object(rp, "market_clock", mock_clock),
            patch.object(rp, "_run_full_scan_cycle", scan_and_flip),
            patch("asyncio.sleep", new_callable=AsyncMock),
        ):
            await asyncio.wait_for(rp.main_loop(), timeout=2.0)

        assert call_count == 1

    @pytest.mark.asyncio
    async def test_exits_once_post_close_buffer_has_elapsed(self):
        """After the close buffer, main_loop should stop instead of idling forever."""
        import scripts.run_paper as rp

        mock_clock = MagicMock()
        mock_clock.is_market_open.return_value = False
        mock_clock.is_pre_market.return_value = False

        with (
            patch.object(rp, "_shutdown_called", False),
            patch.object(rp, "market_clock", mock_clock),
            patch.object(rp, "_is_past_post_close_buffer", return_value=True),
            patch.object(rp, "append_bootstrap_log", Mock()) as mock_bootstrap,
            patch("scripts.run_paper.asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
        ):
            await asyncio.wait_for(rp.main_loop(), timeout=2.0)

        mock_bootstrap.assert_any_call("main_loop: post-close buffer elapsed")
        mock_sleep.assert_not_awaited()
        mock_clock.next_market_open.assert_not_called()
