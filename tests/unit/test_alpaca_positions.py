from __future__ import annotations

from data.brokers.alpaca import _position_from_alpaca


def test_position_from_alpaca_preserves_negative_short_qty():
    position = _position_from_alpaca(
        {
            "symbol": "SPY260414C00691000",
            "qty": "-3",
            "side": "short",
            "avg_entry_price": "0.54",
            "market_value": "-366",
            "unrealized_pl": "-204",
            "unrealized_plpc": "-1.25926",
            "asset_class": "us_option",
        }
    )

    assert position.qty == -3
    assert position.asset_class == "us_option"


def test_position_from_alpaca_derives_negative_qty_from_short_side_when_qty_is_positive():
    position = _position_from_alpaca(
        {
            "symbol": "SPY260414P00676000",
            "qty": "3",
            "side": "short",
            "avg_entry_price": "0.05",
            "market_value": "-12",
            "unrealized_pl": "3",
            "unrealized_plpc": "0.2",
            "asset_class": "us_option",
        }
    )

    assert position.qty == -3
    assert position.asset_class == "us_option"
