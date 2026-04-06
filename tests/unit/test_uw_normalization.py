from __future__ import annotations

from datetime import UTC, date, datetime

from services.uw_normalization import (
    build_uw_context_record,
    group_related_uw_flows,
    normalize_uw_trade,
)


def _flow_row(
    *,
    ticker: str,
    created_at: datetime,
    option_type: str = "call",
    side: str = "ask",
    premium: float = 1_000_000.0,
    volume: int = 2000,
    open_interest: int = 1000,
    strike: float = 100.0,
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


def test_trade_outside_claimed_window_is_marked_correctly():
    render_time = datetime(2026, 3, 31, 15, 0, tzinfo=UTC)
    window_start = datetime(2026, 3, 31, 14, 0, tzinfo=UTC)
    window_end = datetime(2026, 3, 31, 15, 0, tzinfo=UTC)
    row = _flow_row(
        ticker="SPY",
        created_at=datetime(2026, 3, 31, 12, 30, tzinfo=UTC),
    )

    normalized = normalize_uw_trade(
        row,
        render_time=render_time,
        report_window_start=window_start,
        report_window_end=window_end,
    )

    assert normalized["in_claimed_window"] is False


def test_age_minutes_at_render_is_computed_from_trade_timestamp():
    render_time = datetime(2026, 3, 31, 15, 0, tzinfo=UTC)
    row = _flow_row(
        ticker="AAPL",
        created_at=datetime(2026, 3, 31, 14, 15, tzinfo=UTC),
    )

    normalized = normalize_uw_trade(row, render_time=render_time)

    assert normalized["age_minutes_at_render"] == 45.0


def test_stale_flow_downgrades_confidence_and_usage():
    render_time = datetime(2026, 3, 31, 18, 0, tzinfo=UTC)
    row = _flow_row(
        ticker="AAPL",
        created_at=datetime(2026, 3, 30, 10, 0, tzinfo=UTC),
    )

    normalized = normalize_uw_trade(row, render_time=render_time)

    assert normalized["recency_bucket"] == "stale"
    assert normalized["directional_confidence"] == "context_only"
    assert normalized["usage_mode"] in {"display_only", "ignore"}


def test_mid_heavy_index_flow_becomes_context_only():
    render_time = datetime(2026, 3, 31, 15, 0, tzinfo=UTC)
    row = _flow_row(
        ticker="SPXW",
        created_at=datetime(2026, 3, 31, 14, 45, tzinfo=UTC),
        option_type="put",
        side="mid",
        premium=12_000_000.0,
        volume=300,
        open_interest=40,
        all_opening_trades=False,
    )

    normalized = normalize_uw_trade(row, render_time=render_time)

    assert normalized["index_macro_proxy"] is True
    assert normalized["directional_confidence"] == "context_only"
    assert normalized["usage_mode"] == "display_only"


def test_likely_closing_flow_cannot_rank_as_strong_prep_context():
    render_time = datetime(2026, 3, 31, 15, 0, tzinfo=UTC)
    context = build_uw_context_record(
        symbol="SPY",
        rows=[
            _flow_row(
                ticker="SPY",
                created_at=datetime(2026, 3, 31, 14, 40, tzinfo=UTC),
                option_type="call",
                side="mid",
                premium=2_000_000.0,
                volume=900,
                open_interest=1200,
                all_opening_trades=False,
                has_multileg=True,
            )
        ],
        render_time=render_time,
    )

    assert context is not None
    assert context["likely_closing_flow"] is True
    assert context["usage_mode"] == "display_only"
    assert context["uw_trust_tier"] == "C"


def test_opposite_side_same_time_spx_prints_are_flagged_as_possible_paired_structure():
    render_time = datetime(2026, 3, 31, 15, 0, tzinfo=UTC)
    contexts = group_related_uw_flows(
        [
            _flow_row(
                ticker="SPXW",
                created_at=datetime(2026, 3, 31, 14, 45, tzinfo=UTC),
                option_type="call",
                side="ask",
                premium=15_000_000.0,
                strike=5600,
                all_opening_trades=True,
            ),
            _flow_row(
                ticker="SPXW",
                created_at=datetime(2026, 3, 31, 14, 46, tzinfo=UTC),
                option_type="put",
                side="ask",
                premium=13_000_000.0,
                strike=5450,
                all_opening_trades=True,
            ),
        ],
        render_time=render_time,
    )

    assert len(contexts) == 1
    assert contexts[0]["possible_paired_structure"] is True
    assert contexts[0]["usage_mode"] == "display_only"


def test_premarket_only_flow_does_not_get_strong_usage_mode():
    render_time = datetime(2026, 3, 31, 12, 0, tzinfo=UTC)
    context = build_uw_context_record(
        symbol="TSLA",
        rows=[
            _flow_row(
                ticker="TSLA",
                created_at=datetime(2026, 3, 31, 11, 15, tzinfo=UTC),
                option_type="call",
                side="ask",
                premium=1_800_000.0,
                volume=2500,
                open_interest=900,
                all_opening_trades=True,
            )
        ],
        render_time=render_time,
    )

    assert context is not None
    assert context["session_label"] == "premarket_only"
    assert context["usage_mode"] == "prep_context_only"


def test_index_premarket_flow_keeps_full_weight_for_options_context():
    render_time = datetime(2026, 3, 31, 12, 0, tzinfo=UTC)
    context = build_uw_context_record(
        symbol="SPY",
        rows=[
            _flow_row(
                ticker="SPY",
                created_at=datetime(2026, 3, 31, 11, 15, tzinfo=UTC),
                option_type="call",
                side="ask",
                premium=1_800_000.0,
                volume=2500,
                open_interest=900,
                strike=570.0,
                all_opening_trades=True,
            )
        ],
        render_time=render_time,
    )

    assert context is not None
    assert context["index_macro_proxy"] is True
    assert context["session_label"] == "premarket_only"
    assert context["directional_confidence"] == "high"
    assert context["usage_mode"] == "ranking_tiebreak_only"
    assert context["uw_trust_tier"] in {"A", "B"}


def test_group_related_uw_flows_splits_same_symbol_different_expiry_clusters():
    render_time = datetime(2026, 3, 31, 15, 0, tzinfo=UTC)
    contexts = group_related_uw_flows(
        [
            _flow_row(
                ticker="AAPL",
                created_at=datetime(2026, 3, 31, 14, 40, tzinfo=UTC),
                premium=700_000.0,
                expiry="2026-04-17",
                strike=210,
                all_opening_trades=True,
            ),
            _flow_row(
                ticker="AAPL",
                created_at=datetime(2026, 3, 31, 14, 41, tzinfo=UTC),
                premium=650_000.0,
                expiry="2026-05-15",
                strike=215,
                all_opening_trades=True,
            ),
        ],
        render_time=render_time,
    )

    assert len(contexts) == 2
    assert {context["top_contract_expiry"] for context in contexts} == {"2026-04-17", "2026-05-15"}
    assert {context["premium_total"] for context in contexts} == {700_000.0, 650_000.0}


def test_repeated_regular_hours_ask_side_flow_scores_above_noisy_flow():
    render_time = datetime(2026, 3, 31, 20, 0, tzinfo=UTC)
    strong = build_uw_context_record(
        symbol="AAPL",
        rows=[
            _flow_row(
                ticker="AAPL",
                created_at=datetime(2026, 3, 31, 15, 10, tzinfo=UTC),
                premium=1_500_000.0,
                all_opening_trades=True,
                strike=210,
            ),
            _flow_row(
                ticker="AAPL",
                created_at=datetime(2026, 3, 31, 15, 12, tzinfo=UTC),
                premium=1_300_000.0,
                all_opening_trades=True,
                strike=215,
            ),
        ],
        render_time=render_time,
    )
    noisy = build_uw_context_record(
        symbol="SPY",
        rows=[
            _flow_row(
                ticker="SPY",
                created_at=datetime(2026, 3, 31, 15, 10, tzinfo=UTC),
                option_type="put",
                side="mid",
                premium=4_000_000.0,
                volume=800,
                open_interest=1200,
                all_opening_trades=False,
                has_multileg=True,
            )
        ],
        render_time=render_time,
    )

    assert strong is not None and noisy is not None
    assert strong["context_score"] > noisy["context_score"]
    assert strong["uw_trust_tier"] in {"A", "B"}
    assert noisy["uw_trust_tier"] == "C"


def test_prep_board_reuses_same_normalized_classification():
    import scripts.uw_next_session_prep as prep

    now_et = datetime(2026, 3, 31, 8, 0, tzinfo=prep.ET)
    row = _flow_row(
        ticker="AAPL",
        created_at=datetime(2026, 3, 30, 15, 10, tzinfo=prep.ET),
        option_type="call",
        side="ask",
        premium=1_400_000.0,
        volume=4200,
        open_interest=1200,
        strike=210,
        all_opening_trades=True,
    )
    context = build_uw_context_record(
        symbol="AAPL",
        rows=[row],
        render_time=now_et,
        market_tide_rows=[
            {"net_call_premium": "1500000", "net_put_premium": "-200000"},
        ],
    )
    board = prep.build_uw_next_session_board(
        symbols=["AAPL"],
        prep_date=date(2026, 3, 31),
        flow_rows_by_symbol={"AAPL": [row]},
        market_tide_rows=[
            {"net_call_premium": "1500000", "net_put_premium": "-200000"},
        ],
        now_et=now_et,
    )

    assert context is not None
    assert board[0]["usage_mode"] == context["usage_mode"]
    assert board[0]["directional_confidence"] == context["directional_confidence"]
    assert board[0]["session_label"] == context["session_label"]


def test_malformed_fields_fail_soft():
    normalized = normalize_uw_trade({"ticker": "QQQ", "total_premium": "oops"})

    assert normalized["symbol"] == "QQQ"
    assert normalized["premium_total"] == 0.0
    assert normalized["usage_mode"] == "ignore"
