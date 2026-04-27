from __future__ import annotations

from argparse import Namespace
from unittest.mock import AsyncMock, patch

import pytest

from config.settings import IndexReactionConfig
from engines.index_reaction.runtime import _bar_fetch_limit


@pytest.mark.asyncio
async def test_run_index_reaction_disconnects_cleanly_when_runtime_init_fails():
    import scripts.run_index_reaction as mod

    args = Namespace(
        once=False,
        build_snapshots_only=False,
        refresh_snapshots=False,
        refresh_gamma=False,
        dry_run=False,
    )

    with (
        patch.object(mod.db, "init", AsyncMock()),
        patch.object(mod, "_write_service_status", AsyncMock()),
        patch.object(mod.index_monitoring_state, "ensure_schema", AsyncMock()),
        patch.object(mod, "_build_index_broker", return_value=None),
        patch.object(mod.execution_broker, "connect", AsyncMock(return_value=True)),
        patch.object(mod.execution_broker, "disconnect", AsyncMock()) as mock_disconnect,
        patch.object(
            mod,
            "IndexReactionRuntime",
            side_effect=RuntimeError("boom"),
        ),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            await mod._run(args)

    mock_disconnect.assert_awaited_once()


@pytest.mark.asyncio
async def test_run_index_reaction_disconnects_dedicated_broker_when_runtime_init_fails():
    import scripts.run_index_reaction as mod

    args = Namespace(
        once=False,
        build_snapshots_only=False,
        refresh_snapshots=False,
        refresh_gamma=False,
        dry_run=False,
    )
    dedicated_broker = type(
        "DedicatedBroker",
        (),
        {
            "connect": AsyncMock(return_value=True),
            "disconnect": AsyncMock(),
        },
    )()

    with (
        patch.object(mod.db, "init", AsyncMock()),
        patch.object(mod, "_write_service_status", AsyncMock()),
        patch.object(mod.index_monitoring_state, "ensure_schema", AsyncMock()),
        patch.object(mod, "_build_index_broker", return_value=dedicated_broker),
        patch.object(
            mod,
            "IndexReactionRuntime",
            side_effect=RuntimeError("boom"),
        ),
    ):
        with pytest.raises(RuntimeError, match="boom"):
            await mod._run(args)

    dedicated_broker.connect.assert_awaited_once()
    dedicated_broker.disconnect.assert_awaited_once()


def test_bar_fetch_limit_covers_configured_lookback_window():
    cfg = IndexReactionConfig(
        bar_timeframe="1Min",
        bar_lookback_minutes=20,
        volume_lookback_bars=10,
        confirmation_bars=2,
    )

    assert _bar_fetch_limit(cfg) == 22
