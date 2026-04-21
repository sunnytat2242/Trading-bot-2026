from __future__ import annotations

from datetime import UTC, date, datetime

from core.models import OptionType
from engines.options.exits import ExitRules, ExitStrategy
from engines.options.models import MonitoredPosition
from engines.options.monitoring import MonitoringEngine


def _make_position(
    *,
    entry_price: float = 1.50,
    current_price: float = 0.75,
    is_credit_spread: bool = True,
    option_type: OptionType = OptionType.PUT,
    strike: float = 185.0,
    underlying_price: float = 190.0,
    dte: int = 10,
    holding_days: int = 2,
) -> MonitoredPosition:
    """Build a MonitoredPosition with explicit dte and holding_days for test determinism."""
    if entry_price > 0 and is_credit_spread:
        pnl_pct = (entry_price - current_price) / entry_price
    elif entry_price > 0:
        pnl_pct = (current_price / entry_price) - 1.0
    else:
        pnl_pct = 0.0
    spread_pct = abs(current_price * 0.1) / max(current_price, 0.01)
    return MonitoredPosition(
        trade_id=1,
        ticker="AAPL",
        option_type=option_type,
        expiry=date(2026, 5, 1),
        strike=strike,
        contracts=2,
        entry_price=entry_price,
        current_price=current_price,
        underlying_price=underlying_price,
        quote_time=datetime.now(UTC),
        unrealized_pnl_pct=pnl_pct,
        dte=dte,
        spread_pct=spread_pct,
        holding_days=holding_days,
        is_credit_spread=is_credit_spread,
        net_credit_received=entry_price,
        long_strike=180.0,
    )


class TestCreditSpreadPnl:
    """Tests for the PnL formula via build_snapshot (inverted for credit spreads)."""

    def _snap(self, entry_price: float, current_price: float) -> MonitoredPosition:
        engine = MonitoringEngine()
        return engine.build_snapshot(
            trade_id=1,
            ticker="AAPL",
            option_type=OptionType.PUT,
            expiry=date(2026, 5, 1),
            strike=185.0,
            contracts=2,
            entry_price=entry_price,
            current_price=current_price,
            underlying_price=190.0,
            quote_time=datetime.now(UTC),
            bid=current_price * 0.95 if current_price > 0 else 0,
            ask=current_price * 1.05 if current_price > 0 else 0,
            is_credit_spread=True,
            net_credit_received=entry_price,
            long_strike=180.0,
        )

    def test_profit_when_spread_decays(self):
        pos = self._snap(entry_price=1.50, current_price=0.75)
        # pnl = (1.50 - 0.75) / 1.50 = 0.50
        assert abs(pos.unrealized_pnl_pct - 0.50) < 1e-6

    def test_max_profit_when_spread_zero(self):
        pos = self._snap(entry_price=1.50, current_price=0.0)
        assert abs(pos.unrealized_pnl_pct - 1.0) < 1e-6

    def test_loss_when_spread_expands(self):
        # spread expanded to 4.50 (3x the credit), pnl = (1.50 - 4.50) / 1.50 = -2.0
        pos = self._snap(entry_price=1.50, current_price=4.50)
        assert abs(pos.unrealized_pnl_pct - (-2.0)) < 1e-6

    def test_pnl_zero_at_breakeven(self):
        pos = self._snap(entry_price=1.50, current_price=1.50)
        assert abs(pos.unrealized_pnl_pct) < 1e-6

    def test_long_option_formula_unchanged(self):
        # Non-credit-spread position uses original formula
        engine = MonitoringEngine()
        pos = engine.build_snapshot(
            trade_id=2,
            ticker="AAPL",
            option_type=OptionType.CALL,
            expiry=date(2026, 5, 1),
            strike=200.0,
            contracts=1,
            entry_price=2.0,
            current_price=3.0,
            underlying_price=195.0,
            quote_time=datetime.now(UTC),
            bid=2.9,
            ask=3.1,
        )
        # pnl = (3.0 / 2.0) - 1 = 0.5
        assert abs(pos.unrealized_pnl_pct - 0.5) < 1e-6
        assert pos.is_credit_spread is False


class TestCreditSpreadExitStrategy:
    def _strategy(self) -> ExitStrategy:
        return ExitStrategy(
            ExitRules(
                credit_spread_profit_pct=0.50,
                credit_spread_adverse_cost_multiple=2.00,
                credit_spread_loss_pct=2.00,
                min_dte_exit=3,
            )
        )

    def test_take_profit_at_50pct(self):
        strategy = self._strategy()
        pos = _make_position(entry_price=1.50, current_price=0.75, dte=8)
        # pnl = 0.50 → exactly at threshold
        decision = strategy.decide(pos)
        assert decision.action == "exit"
        assert decision.reason == "credit_spread_take_profit"

    def test_take_profit_above_threshold(self):
        strategy = self._strategy()
        pos = _make_position(entry_price=1.50, current_price=0.50, dte=8)
        # pnl = (1.50 - 0.50) / 1.50 ≈ 0.667 > 0.50
        decision = strategy.decide(pos)
        assert decision.action == "exit"
        assert decision.reason == "credit_spread_take_profit"

    def test_hold_within_bounds(self):
        strategy = self._strategy()
        pos = _make_position(entry_price=1.50, current_price=1.10, dte=8)
        # pnl ≈ 0.27 — below TP, above SL
        decision = strategy.decide(pos)
        assert decision.action == "hold"

    def test_stop_loss_at_2x_credit(self):
        strategy = ExitStrategy(
            ExitRules(
                credit_spread_profit_pct=0.50,
                credit_spread_adverse_cost_multiple=10.00,
                credit_spread_loss_pct=2.00,
                min_dte_exit=3,
            )
        )
        pos = _make_position(entry_price=1.50, current_price=4.50, dte=8)
        # pnl = -2.0 → exactly at SL threshold
        decision = strategy.decide(pos)
        assert decision.action == "exit"
        assert decision.reason == "credit_spread_stop_loss"

    def test_adverse_expansion_exits_at_2x_close_cost(self):
        strategy = self._strategy()
        pos = _make_position(entry_price=1.50, current_price=3.00, dte=8)
        decision = strategy.decide(pos)
        assert decision.action == "exit"
        assert decision.reason == "credit_spread_adverse_expansion"

    def test_bull_put_spread_exits_when_short_strike_is_breached(self):
        strategy = self._strategy()
        pos = _make_position(
            entry_price=1.50,
            current_price=1.10,
            option_type=OptionType.PUT,
            strike=31.0,
            underlying_price=30.95,
            dte=8,
        )
        decision = strategy.decide(pos)
        assert decision.action == "exit"
        assert decision.reason == "credit_spread_short_strike_breached"

    def test_bear_call_spread_exits_when_short_strike_is_breached(self):
        strategy = self._strategy()
        pos = _make_position(
            entry_price=1.50,
            current_price=1.10,
            option_type=OptionType.CALL,
            strike=20.0,
            underlying_price=20.05,
            dte=8,
        )
        decision = strategy.decide(pos)
        assert decision.action == "exit"
        assert decision.reason == "credit_spread_short_strike_breached"

    def test_low_dte_exit(self):
        strategy = self._strategy()
        pos = _make_position(entry_price=1.50, current_price=1.10, dte=2)
        decision = strategy.decide(pos)
        assert decision.action == "exit"
        assert decision.reason == "low_dte"

    def test_time_stop_fires(self):
        strategy = ExitStrategy(
            ExitRules(
                credit_spread_profit_pct=0.50,
                credit_spread_adverse_cost_multiple=2.00,
                credit_spread_loss_pct=2.00,
                min_dte_exit=3,
                time_stop_days=10,
                time_stop_min_gain_pct=0.10,
            )
        )
        pos = _make_position(entry_price=1.50, current_price=1.40, dte=8, holding_days=10)
        # pnl ≈ 0.067 < 0.10 threshold → time stop
        decision = strategy.decide(pos)
        assert decision.action == "exit"
        assert "time_stop" in decision.reason

    def test_non_credit_spread_uses_regular_logic(self):
        strategy = ExitStrategy(ExitRules(take_profit_pct=1.0, stop_loss_pct=0.50))
        engine = MonitoringEngine()
        pos = engine.build_snapshot(
            trade_id=3,
            ticker="AAPL",
            option_type=OptionType.CALL,
            expiry=date(2026, 5, 1),
            strike=200.0,
            contracts=1,
            entry_price=2.0,
            current_price=1.0,  # 50% loss
            underlying_price=195.0,
            quote_time=datetime.now(UTC),
            bid=0.9,
            ask=1.1,
        )
        decision = strategy.decide(pos)
        assert decision.action == "exit"
        assert decision.reason == "stop_loss"
