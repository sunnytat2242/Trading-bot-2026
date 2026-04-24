from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime

from config.settings import IndexReactionConfig
from services.uw_alert_artifact import (
    _archive_path,
    _artifact_path,
    find_matching_index_alert_record,
    index_flow_artifact_symbols,
    load_index_alert_records,
    load_index_flow_archive_records,
    persist_index_alert_records,
    persist_index_flow_archive_records,
    summarize_index_flow_archive,
    summarize_index_flow_artifact,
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
        spy_context_symbols=("SPX", "SPXW"),
        snapshot_directory=str(tmp_path),
    )

    assert index_flow_artifact_symbols(cfg) == ("SPY", "QQQ", "SPX", "SPXW")


def test_persist_index_alert_records_keeps_spx_context_rows(tmp_path):
    cfg = IndexReactionConfig(
        symbols=("SPY", "QQQ"),
        spy_context_symbols=("SPX", "SPXW"),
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


def test_persist_index_alert_records_keeps_spxw_context_rows(tmp_path):
    cfg = IndexReactionConfig(
        symbols=("SPY", "QQQ"),
        spy_context_symbols=("SPX", "SPXW"),
        snapshot_directory=str(tmp_path),
    )
    written = persist_index_alert_records(
        [
            {
                "id": "spxw-1",
                "ticker": "SPXW",
                "type": "put",
                "strike": 6400,
                "total_premium": 34_500_000.0,
                "created_at": "2026-04-01T14:45:13Z",
            }
        ],
        config=cfg,
    )

    loaded = load_index_alert_records(config=cfg, symbols=("SPXW",))

    assert written == 1
    assert len(loaded) == 1
    assert loaded[0]["ticker"] == "SPXW"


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


def test_find_matching_index_alert_record_matches_exact_spx_alert_shape(tmp_path):
    cfg = IndexReactionConfig(
        symbols=("SPY", "QQQ"),
        spy_context_symbols=("SPX",),
        snapshot_directory=str(tmp_path),
    )
    persist_index_alert_records(
        [
            {
                "id": "34aa075a-d272-452c-bb62-f6a843db1b83",
                "ticker": "SPX",
                "type": "call",
                "strike": "7250",
                "expiry": "2026-08-21",
                "total_premium": "162211000",
                "total_ask_side_prem": "0",
                "total_bid_side_prem": "0",
                "volume": 7174,
                "open_interest": 9304,
                "volume_oi_ratio": "0.771066208082545",
                "has_multileg": False,
                "all_opening_trades": False,
                "created_at": "2026-04-22T16:00:21.025853Z",
            }
        ],
        config=cfg,
        now=datetime(2026, 4, 22, 16, 5, tzinfo=UTC),
    )

    matched = find_matching_index_alert_record(
        config=cfg,
        symbol="SPX",
        timestamp="2026-04-22T16:00:21Z",
        expiration="2026-08-21",
        strike=7250.0,
        option_type="call",
        total_premium=162_211_000.0,
        side="mid",
    )

    assert matched is not None
    assert matched["id"] == "34aa075a-d272-452c-bb62-f6a843db1b83"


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


def test_find_matching_index_alert_record_can_fall_back_to_archive(tmp_path):
    cfg = IndexReactionConfig(
        symbols=("SPY", "QQQ"),
        spy_context_symbols=("SPX",),
        snapshot_directory=str(tmp_path),
    )
    persist_index_flow_archive_records(
        [
            {
                "id": "spx-archive-1",
                "ticker": "SPX",
                "type": "call",
                "strike": 7250,
                "expiration": "2026-08-21",
                "total_premium": 162_211_000.0,
                "side": "mid",
                "created_at": "2026-04-22T16:00:21Z",
            }
        ],
        config=cfg,
        now=datetime(2026, 4, 22, 16, 5, tzinfo=UTC),
    )

    matched = find_matching_index_alert_record(
        config=cfg,
        symbol="SPX",
        timestamp="2026-04-22T16:00:21Z",
        expiration="2026-08-21",
        strike=7250.0,
        option_type="call",
        total_premium=162_211_000.0,
        side="mid",
    )

    assert matched is not None
    assert matched["id"] == "spx-archive-1"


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


def test_summarize_index_flow_artifact_uses_newest_timestamp_per_symbol(tmp_path):
    cfg = IndexReactionConfig(
        symbols=("SPY",),
        snapshot_directory=str(tmp_path),
    )
    persist_index_alert_records(
        [
            {
                "id": "spy-new",
                "ticker": "SPY",
                "type": "call",
                "strike": 510,
                "total_premium": 12_000_000.0,
                "created_at": "2026-04-01T14:05:00Z",
            },
            {
                "id": "spy-old",
                "ticker": "SPY",
                "type": "call",
                "strike": 510,
                "total_premium": 11_000_000.0,
                "created_at": "2026-03-31T14:05:00Z",
            },
        ],
        config=cfg,
    )

    summary = summarize_index_flow_artifact(config=cfg, symbols=("SPY",))

    assert summary["per_symbol"]["SPY"] == 2
    assert summary["latest_by_symbol"]["SPY"] == "2026-04-01T14:05:00+00:00"


def test_persist_index_alert_records_retains_minimum_rows_per_symbol(tmp_path):
    cfg = IndexReactionConfig(
        symbols=("SPY", "QQQ"),
        spy_context_symbols=("SPX",),
        snapshot_directory=str(tmp_path),
        artifact_max_total_records=20,
        artifact_min_records_per_symbol=2,
    )
    rows = []
    for index in range(20):
        rows.append(
            {
                "id": f"spx-{index}",
                "ticker": "SPX",
                "type": "put",
                "strike": 6000 + index,
                "total_premium": 10_000_000.0 + index,
                "created_at": f"2026-04-01T14:{index:02d}:00Z",
            }
        )
    rows.extend(
        [
            {
                "id": "qqq-a",
                "ticker": "QQQ",
                "type": "call",
                "strike": 500,
                "total_premium": 9_000_000.0,
                "created_at": "2026-04-01T13:30:00Z",
            },
            {
                "id": "qqq-b",
                "ticker": "QQQ",
                "type": "call",
                "strike": 505,
                "total_premium": 8_500_000.0,
                "created_at": "2026-04-01T13:31:00Z",
            },
        ]
    )

    persist_index_alert_records(rows, config=cfg)

    loaded = load_index_alert_records(config=cfg, symbols=("SPY", "QQQ", "SPX"))

    assert len(loaded) == 20
    assert sum(1 for row in loaded if row["ticker"] == "QQQ") == 2


def test_persist_index_flow_archive_records_keeps_all_rows_beyond_live_cap(tmp_path):
    cfg = IndexReactionConfig(
        symbols=("SPY", "QQQ"),
        snapshot_directory=str(tmp_path),
        artifact_max_total_records=20,
        artifact_min_records_per_symbol=2,
    )
    rows = []
    for index in range(30):
        rows.append(
            {
                "id": f"spy-{index}",
                "ticker": "SPY",
                "type": "call",
                "strike": 500 + index,
                "total_premium": 10_000_000.0 + index,
                "created_at": f"2026-04-01T14:{index % 60:02d}:00Z",
            }
        )

    live_written = persist_index_alert_records(rows, config=cfg)
    archive_written = persist_index_flow_archive_records(rows, config=cfg)

    live_loaded = load_index_alert_records(config=cfg, symbols=("SPY",))
    archive_loaded = load_index_flow_archive_records(config=cfg, symbols=("SPY",))

    assert live_written == 30
    assert archive_written == 30
    assert len(live_loaded) == cfg.artifact_max_total_records
    assert len(archive_loaded) == 30
    assert _archive_path(cfg).exists()


def test_summarize_index_flow_archive_uses_all_retained_rows(tmp_path):
    cfg = IndexReactionConfig(
        symbols=("SPY", "QQQ"),
        snapshot_directory=str(tmp_path),
    )
    persist_index_flow_archive_records(
        [
            {
                "id": "spy-new",
                "ticker": "SPY",
                "type": "call",
                "strike": 510,
                "total_premium": 12_000_000.0,
                "created_at": "2026-04-01T14:05:00Z",
            },
            {
                "id": "spy-old",
                "ticker": "SPY",
                "type": "call",
                "strike": 510,
                "total_premium": 11_000_000.0,
                "created_at": "2026-03-31T14:05:00Z",
            },
            {
                "id": "qqq-new",
                "ticker": "QQQ",
                "type": "put",
                "strike": 430,
                "total_premium": 9_000_000.0,
                "created_at": "2026-04-01T15:05:00Z",
            },
        ],
        config=cfg,
    )

    summary = summarize_index_flow_archive(config=cfg)

    assert summary["record_count"] == 3
    assert summary["per_symbol"]["SPY"] == 2
    assert summary["per_symbol"]["QQQ"] == 1
    assert summary["latest_by_symbol"]["SPY"] == "2026-04-01T14:05:00+00:00"
