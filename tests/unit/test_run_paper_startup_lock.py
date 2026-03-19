from __future__ import annotations

from unittest.mock import patch

import pytest


@pytest.mark.asyncio
async def test_startup_duplicate_lock_does_not_write_runtime_state():
    import scripts.run_paper as rp

    with patch.object(rp, "append_bootstrap_log"), \
         patch.object(rp, "acquire_instance_lock", return_value=(False, "12345")), \
         patch.object(rp, "write_runtime_state") as mock_write_state, \
         patch.object(rp.market_clock, "is_market_open", return_value=True):
        started = await rp.startup()

    assert started is False
    mock_write_state.assert_not_called()


@pytest.mark.asyncio
async def test_startup_releases_lock_if_runtime_state_write_fails():
    import scripts.run_paper as rp

    with patch.object(rp, "append_bootstrap_log"), \
         patch.object(rp, "acquire_instance_lock", return_value=(True, "12345")), \
         patch.object(rp, "write_runtime_state", side_effect=RuntimeError("disk full")), \
         patch.object(rp, "release_instance_lock") as mock_release_lock, \
         patch.object(rp.market_clock, "is_market_open", return_value=True):
        with pytest.raises(RuntimeError, match="disk full"):
            await rp.startup()

    mock_release_lock.assert_called_once()
