from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import pytest


def _flow_row(
    *,
    ticker: str,
    created_at: datetime,
    option_type: str,
    side: str,
    premium: float,
    volume: int,
    open_interest: int,
    strike: float,
    expiry: str = "2026-04-17",
    all_opening_trades: bool | None = None,
    has_multileg: bool = False,
) -> dict[str, object]:
    row = {
        "ticker": ticker,
        "created_at": created_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "type": option_type,
        "side": side,
        "total_premium": premium,
        "volume": volume,
        "open_interest": open_interest,
        "volume_oi_ratio": round(volume / max(open_interest, 1), 2),
        "strike": strike,
        "expiry": expiry,
        "has_multileg": has_multileg,
        "option_chain": f"{ticker}_{expiry}_{option_type}_{strike}",
    }
    if all_opening_trades is not None:
        row["all_opening_trades"] = all_opening_trades
    return row


@pytest.mark.asyncio
async def test_regular_hours_confirmed_repeated_flow_ranks_above_noisy_flow():
    import scripts.uw_next_session_prep as prep

    now_et = datetime(2026, 3, 31, 8, 0, tzinfo=prep.ET)
    prep_date = date(2026, 3, 31)
    bullish_rows = [
        _flow_row(
            ticker="AAPL",
            created_at=datetime(2026, 3, 30, 15, 10, tzinfo=prep.ET),
            option_type="call",
            side="ask",
            premium=1_400_000,
            volume=4200,
            open_interest=1200,
            strike=210,
            all_opening_trades=True,
        ),
        _flow_row(
            ticker="AAPL",
            created_at=datetime(2026, 3, 30, 15, 18, tzinfo=prep.ET),
            option_type="call",
            side="ask",
            premium=1_250_000,
            volume=3600,
            open_interest=1100,
            strike=215,
            all_opening_trades=True,
        ),
        _flow_row(
            ticker="AAPL",
            created_at=datetime(2026, 3, 30, 15, 25, tzinfo=prep.ET),
            option_type="call",
            side="ask",
            premium=1_100_000,
            volume=3100,
            open_interest=1000,
            strike=215,
            all_opening_trades=True,
        ),
    ]
    noisy_rows = [
        _flow_row(
            ticker="TSLA",
            created_at=datetime(2026, 3, 31, 7, 10, tzinfo=prep.ET),
            option_type="call",
            side="mid",
            premium=2_000_000,
            volume=900,
            open_interest=1200,
            strike=400,
            all_opening_trades=False,
            has_multileg=True,
        ),
    ]
    board = prep.build_uw_next_session_board(
        symbols=["TSLA", "AAPL"],
        prep_date=prep_date,
        flow_rows_by_symbol={"AAPL": bullish_rows, "TSLA": noisy_rows},
        market_tide_rows=[
            {"net_call_premium": "1500000", "net_put_premium": "-200000"},
            {"net_call_premium": "1200000", "net_put_premium": "-100000"},
        ],
        now_et=now_et,
    )

    assert [item["symbol"] for item in board] == ["AAPL", "TSLA"]
    assert board[0]["regular_hours_confirmed"] is True
    assert board[0]["uw_trust_tier"] == "A"
    assert board[0]["repeat_same_direction_count"] >= 3
    assert board[0]["uw_prep_score"] > board[1]["uw_prep_score"]


def test_stale_premarket_only_flow_scores_conservatively():
    import scripts.uw_next_session_prep as prep

    now_et = datetime(2026, 3, 31, 13, 0, tzinfo=prep.ET)
    entry = prep.build_symbol_uw_prep_entry(
        symbol="SPY",
        prep_date=date(2026, 3, 31),
        rows=[
            _flow_row(
                ticker="SPY",
                created_at=datetime(2026, 3, 31, 7, 0, tzinfo=prep.ET),
                option_type="call",
                side="mid",
                premium=1_200_000,
                volume=800,
                open_interest=1000,
                strike=650,
                all_opening_trades=False,
                has_multileg=True,
            )
        ],
        market_tide_rows=[],
        now_et=now_et,
    )

    assert entry is not None
    assert entry.session_label == "premarket_only"
    assert entry.stale_flow_flag is False
    assert entry.uw_prep_score < 45
    assert entry.uw_trust_tier == "C"


def test_snapshot_generation_is_deterministic(tmp_path: Path):
    import scripts.uw_next_session_prep as prep

    payload = prep.build_uw_next_session_snapshot_payload(
        prep_date=date(2026, 3, 31),
        generated_at=datetime(2026, 3, 31, 8, 0, tzinfo=prep.ET),
        board=[
            {
                "symbol": "AAPL",
                "uw_prep_score": 72,
                "uw_trust_tier": "A",
                "notes": ["regular-hours flow present"],
            }
        ],
    )
    first = prep.persist_uw_next_session_snapshot(
        prep_date=date(2026, 3, 31),
        payload=payload,
        output_dir=tmp_path,
    )
    initial_text = first.read_text(encoding="utf-8")
    second = prep.persist_uw_next_session_snapshot(
        prep_date=date(2026, 3, 31),
        payload=payload,
        output_dir=tmp_path,
    )

    assert first == second
    assert second.read_text(encoding="utf-8") == initial_text


@pytest.mark.asyncio
async def test_generate_uw_next_session_prep_fails_soft_on_uw_error(monkeypatch):
    import scripts.uw_next_session_prep as prep

    monkeypatch.setattr(prep.settings.uw, "next_session_prep_enabled", True)
    monkeypatch.setattr(prep.settings.uw, "next_session_snapshot_enabled", False)
    monkeypatch.setattr(prep.settings.unusual_whales, "enabled", True)
    monkeypatch.setattr(prep.settings.unusual_whales, "api_key", "uw-test")
    monkeypatch.setattr(
        prep.unusual_whales,
        "get_flow_alerts",
        AsyncMock(side_effect=RuntimeError("uw down")),
    )
    monkeypatch.setattr(
        prep.unusual_whales,
        "get_market_tide",
        AsyncMock(return_value=[]),
    )

    result = await prep.generate_uw_next_session_prep(
        ["AAPL"],
        prep_date=date(2026, 3, 31),
        now_et=datetime(2026, 3, 31, 8, 0, tzinfo=prep.ET),
    )

    assert result["enabled"] is True
    assert result["board"] == []
    assert result["snapshot_path"] is None
    assert "unavailable" in result["message"].lower()


def test_build_board_does_not_mutate_symbol_input():
    import scripts.uw_next_session_prep as prep

    symbols = ["TSLA", "AAPL", "TSLA"]
    original = list(symbols)
    _ = prep.build_uw_next_session_board(
        symbols=symbols,
        prep_date=date(2026, 3, 31),
        flow_rows_by_symbol={},
        market_tide_rows=[],
        now_et=datetime(2026, 3, 31, 8, 0, tzinfo=prep.ET),
    )
    assert symbols == original
