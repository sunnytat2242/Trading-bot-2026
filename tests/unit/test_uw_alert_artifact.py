from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from config.settings import IndexReactionConfig
from services.uw_alert_artifact import (
    _artifact_path,
    index_flow_artifact_symbols,
    load_index_alert_records,
    persist_index_alert_records,
)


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


def test_index_flow_artifact_symbols_include_spy_context_symbols(tmp_path):
    cfg = IndexReactionConfig(
        symbols=("SPY", "QQQ"),
        spy_context_symbols=("SPX",),
        snapshot_directory=str(tmp_path),
    )

    assert index_flow_artifact_symbols(cfg) == ("SPY", "QQQ", "SPX")


def test_persist_index_alert_records_keeps_spx_context_rows(tmp_path):
    cfg = IndexReactionConfig(
        symbols=("SPY", "QQQ"),
        spy_context_symbols=("SPX",),
        snapshot_directory=str(tmp_path),
    )
    written = persist_index_alert_records(
        [
            {
                "id": "spx-1",
                "ticker": "SPX",
                "type": "put",
                "strike": 5100,
                "total_premium": 50_000_000.0,
                "created_at": "2026-03-31T14:05:00Z",
            }
        ],
        config=cfg,
    )

    loaded = load_index_alert_records(config=cfg, symbols=("SPX",))

    assert written == 1
    assert len(loaded) == 1
    assert loaded[0]["ticker"] == "SPX"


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


def test_persist_index_alert_records_rejects_rows_without_timestamp(tmp_path):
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
                "total_premium": 12_000_000.0,
            }
        ],
        config=cfg,
    )

    loaded = load_index_alert_records(config=cfg, symbols=("SPY",))

    assert written == 0
    assert loaded == []


def test_load_index_alert_records_skips_timestampless_rows(tmp_path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
    )
    path = _artifact_path(cfg)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        '{\n  "updated_at": "2026-03-31T14:10:00+00:00",\n  "records": [\n'
        '    {"ticker": "SPY", "type": "call", "total_premium": 12000000.0},\n'
        '    {"ticker": "SPY", "type": "call", "total_premium": 13000000.0, "created_at": "2026-03-31T14:15:00Z"}\n'
        "  ]\n}\n",
        encoding="utf-8",
    )

    loaded = load_index_alert_records(
        config=cfg,
        symbols=("SPY",),
        newer_than=datetime(2026, 3, 31, 14, 0, tzinfo=UTC),
    )

    assert len(loaded) == 1
    assert loaded[0]["total_premium"] == 13_000_000.0


def test_persist_index_alert_records_concurrent_writers_keep_both_rows(tmp_path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
    )
    start = threading.Barrier(2)

    def _write(row_id: str, premium: float, created_at: str) -> int:
        start.wait(timeout=5)
        return persist_index_alert_records(
            [
                {
                    "id": row_id,
                    "ticker": "SPY",
                    "type": "call",
                    "strike": 510,
                    "total_premium": premium,
                    "created_at": created_at,
                }
            ],
            config=cfg,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(_write, "spy-a", 12_000_000.0, "2026-03-31T14:05:00Z"),
            pool.submit(_write, "spy-b", 13_000_000.0, "2026-03-31T14:06:00Z"),
        ]
        results = [future.result(timeout=5) for future in futures]

    loaded = load_index_alert_records(config=cfg, symbols=("SPY",))

    assert results == [1, 1]
    assert {row["id"] for row in loaded} == {"spy-a", "spy-b"}
