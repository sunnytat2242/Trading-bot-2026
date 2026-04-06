from __future__ import annotations

from argparse import Namespace
from unittest.mock import AsyncMock, patch

import pytest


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
