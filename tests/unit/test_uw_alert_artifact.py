from __future__ import annotations

from datetime import UTC, datetime

from config.settings import IndexReactionConfig
from services.uw_alert_artifact import load_index_alert_records, persist_index_alert_records


def test_persist_and_load_index_alert_records_dedupes_and_filters(tmp_path):
    cfg = IndexReactionConfig(
        symbols=("SPY", "QQQ"),
        snapshot_directory=str(tmp_path),
    )
    written = persist_index_alert_records(
        [
            {
                "id": "spy-1",
                "ticker": "SPY",
                "type": "call",
                "strike": 510,
                "total_premium": 12_000_000.0,
                "created_at": "2026-03-31T14:05:00Z",
            },
            {
                "id": "spy-1",
                "ticker": "SPY",
                "type": "call",
                "strike": 510,
                "total_premium": 12_000_000.0,
                "created_at": "2026-03-31T14:05:00Z",
            },
            {
                "id": "iwm-1",
                "ticker": "IWM",
                "type": "call",
                "strike": 220,
                "total_premium": 11_000_000.0,
                "created_at": "2026-03-31T14:06:00Z",
            },
        ],
        config=cfg,
        now=datetime(2026, 3, 31, 14, 10, tzinfo=UTC),
    )

    loaded = load_index_alert_records(
        config=cfg,
        symbols=("SPY",),
        newer_than=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
    )

    assert written == 2
    assert len(loaded) == 1
    assert loaded[0]["ticker"] == "SPY"


def test_persist_index_alert_records_uses_volume_in_fallback_key(tmp_path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
    )
    written = persist_index_alert_records(
        [
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 510,
                "expiration": "2026-04-17",
                "total_premium": 12_000_000.0,
                "volume": 1000,
                "side": "ask",
                "created_at": "2026-03-31T14:05:00Z",
            },
            {
                "ticker": "SPY",
                "type": "call",
                "strike": 510,
                "expiration": "2026-04-17",
                "total_premium": 12_000_000.0,
                "volume": 1200,
                "side": "ask",
                "created_at": "2026-03-31T14:05:00Z",
            },
        ],
        config=cfg,
        now=datetime(2026, 3, 31, 14, 10, tzinfo=UTC),
    )

    loaded = load_index_alert_records(config=cfg, symbols=("SPY",))

    assert written == 2
    assert len(loaded) == 2
