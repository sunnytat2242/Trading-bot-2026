from __future__ import annotations

import pytest

from engine.sector_heat import (
    SectorBasket,
    SectorMemberSnapshot,
    rank_hot_sectors,
    score_sector_heat,
)


def test_sector_heat_ranks_broad_semi_strength_above_single_stock_move():
    semi = SectorBasket(
        name="semiconductors",
        etf="SMH",
        members=("SMH", "AMD", "INTC", "MU", "NVDA"),
    )
    financials = SectorBasket(
        name="financials",
        etf="XLF",
        members=("XLF", "JPM", "BAC", "GS", "C"),
    )
    snapshots = {
        "SMH": SectorMemberSnapshot(
            ticker="SMH",
            intraday_return=0.021,
            volume_ratio=2.2,
            above_vwap=True,
            is_green=True,
        ),
        "AMD": SectorMemberSnapshot("AMD", 0.028, 2.8, True, True),
        "INTC": SectorMemberSnapshot("INTC", 0.033, 3.1, True, True),
        "MU": SectorMemberSnapshot("MU", 0.017, 1.9, True, True),
        "NVDA": SectorMemberSnapshot("NVDA", 0.006, 1.4, True, True),
        "XLF": SectorMemberSnapshot("XLF", 0.001, 1.0, True, True),
        "JPM": SectorMemberSnapshot("JPM", 0.022, 3.0, True, True),
        "BAC": SectorMemberSnapshot("BAC", -0.004, 0.8, False, False),
        "GS": SectorMemberSnapshot("GS", -0.003, 0.9, False, False),
        "C": SectorMemberSnapshot("C", 0.0, 0.7, False, False),
    }

    ranked = rank_hot_sectors(
        baskets=(semi, financials),
        snapshots=snapshots,
        qqq_return=0.004,
        spy_return=0.003,
    )

    assert ranked[0].basket_name == "semiconductors"
    assert ranked[0].heat_score >= 70.0
    assert ranked[0].breadth_green_pct >= 0.80
    assert ranked[1].basket_name == "financials"
    assert ranked[1].heat_score < 70.0


def test_sector_heat_blocks_etf_lag_even_when_breadth_is_positive():
    basket = SectorBasket(
        name="mega_cap_tech",
        etf="XLK",
        members=("XLK", "AAPL", "MSFT", "NVDA"),
    )
    snapshots = {
        "XLK": SectorMemberSnapshot("XLK", -0.003, 1.5, False, False),
        "AAPL": SectorMemberSnapshot("AAPL", 0.010, 1.8, True, True),
        "MSFT": SectorMemberSnapshot("MSFT", 0.008, 1.7, True, True),
        "NVDA": SectorMemberSnapshot("NVDA", 0.012, 2.1, True, True),
    }

    result = score_sector_heat(
        basket=basket,
        snapshots=snapshots,
        qqq_return=0.004,
        spy_return=0.003,
    )

    assert result.is_hot is False
    assert "sector_etf_not_green" in result.reason_codes
    assert "sector_not_outperforming_benchmark" in result.reason_codes
    assert result.heat_score < 70.0


def test_sector_heat_rejects_missing_etf_snapshot():
    basket = SectorBasket(name="energy", etf="XLE", members=("XLE", "XOM", "CVX"))

    result = score_sector_heat(
        basket=basket,
        snapshots={"XOM": SectorMemberSnapshot("XOM", 0.01, 1.5, True, True)},
        qqq_return=0.0,
        spy_return=0.0,
    )

    assert result.is_hot is False
    assert result.heat_score == pytest.approx(0.0)
    assert result.reason_codes == ("missing_sector_etf_snapshot",)
