from __future__ import annotations

import json
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

from engines.zero_dte.models import (
    DayType,
    ExpectedMove,
    MarketContext,
    OptionLegQuote,
    RiskDecision,
    SessionPhase,
    StrategyCandidate,
    StrategyType,
)
from services.zero_dte.persistence import ZeroDTEPersistence


class _FakeTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeConnection:
    def __init__(self) -> None:
        self.executed: list[tuple[str, tuple]] = []
        self.executemany_calls: list[tuple[str, list[tuple]]] = []

    async def execute(self, query: str, *args):
        self.executed.append((query, args))
        return "OK"

    async def executemany(self, query: str, args):
        self.executemany_calls.append((query, list(args)))
        return None

    def transaction(self):
        return _FakeTransaction()


class _FakeAcquire:
    def __init__(self, conn: _FakeConnection) -> None:
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _FakeDB:
    def __init__(self, conn: _FakeConnection) -> None:
        self.conn = conn

    def acquire(self):
        return _FakeAcquire(self.conn)


def _leg(*, leg_id: str, action: str, right: str, strike: float) -> OptionLegQuote:
    return OptionLegQuote(
        leg_id=leg_id,
        action=action,
        right=right,
        strike=strike,
        expiry=datetime(2026, 3, 22, tzinfo=UTC).date(),
        quantity=1,
        bid=1.0,
        ask=1.2,
        mid=1.1,
    )


def _make_candidate() -> StrategyCandidate:
    return StrategyCandidate(
        candidate_id="cand-1",
        trade_id="trade-1",
        strategy=StrategyType.IRON_CONDOR_0DTE,
        symbol="SPX",
        snapshot_time=datetime.now(UTC),
        session_phase=SessionPhase.PRIMARY_ENTRY_WINDOW,
        legs=[
            _leg(leg_id="sp", action="SELL", right="PUT", strike=5200),
            _leg(leg_id="lp", action="BUY", right="PUT", strike=5180),
            _leg(leg_id="sc", action="SELL", right="CALL", strike=5320),
            _leg(leg_id="lc", action="BUY", right="CALL", strike=5340),
        ],
        entry_net_credit=4.5,
        width_points=20,
        max_loss=1550,
        reason_codes=["outside_expected_move", "credit_ok"],
    )


def _make_context() -> MarketContext:
    return MarketContext(
        day_type=DayType.NEUTRAL_BALANCED,
        confidence=0.74,
        recommended_strategies=[StrategyType.IRON_CONDOR_0DTE],
        risk_mode="normal",
        reason_codes=["balanced_open", "premium_sufficient"],
    )


def _make_expected_move() -> ExpectedMove:
    return ExpectedMove(
        symbol="SPX",
        price=5284.2,
        expected_move_points=42.5,
        upper_expected_move=5326.7,
        lower_expected_move=5241.7,
        move_consumed_pct=0.23,
        premium_richness_score=0.66,
    )


@pytest.mark.asyncio
async def test_ensure_schema_executes_sql_once(monkeypatch):
    conn = _FakeConnection()
    svc = ZeroDTEPersistence()

    monkeypatch.setattr("services.zero_dte.persistence.db", _FakeDB(conn))
    monkeypatch.setattr(svc, "_load_schema_sql", lambda: "SELECT 1;")

    await svc.ensure_schema()
    await svc.ensure_schema()

    assert len(conn.executed) == 1
    assert conn.executed[0][0] == "SELECT 1;"


@pytest.mark.asyncio
async def test_save_candidate_persists_header_and_all_legs(monkeypatch):
    conn = _FakeConnection()
    svc = ZeroDTEPersistence()

    monkeypatch.setattr("services.zero_dte.persistence.db", _FakeDB(conn))
    monkeypatch.setattr(svc, "ensure_schema", _noop_async)

    candidate = _make_candidate()
    context = _make_context()
    expected_move = _make_expected_move()

    candidate_id = await svc.save_candidate(
        candidate=candidate,
        market_context=context,
        expected_move=expected_move,
        premium_context={"premium_state": "elevated_intraday", "allow_0dte": True},
        metadata={"source": "unit-test"},
    )

    assert candidate_id == candidate.candidate_id
    assert any("INSERT INTO zero_dte_candidates" in query for query, _ in conn.executed)
    assert any("DELETE FROM zero_dte_candidate_legs" in query for query, _ in conn.executed)
    assert len(conn.executemany_calls) == 1
    leg_rows = conn.executemany_calls[0][1]
    assert len(leg_rows) == 4
    assert leg_rows[0][0] == candidate.candidate_id

    insert_args = next(
        args for query, args in conn.executed if "INSERT INTO zero_dte_candidates" in query
    )
    assert insert_args[0] == "cand-1"
    assert insert_args[2] == "SPX"
    assert insert_args[11] == "neutral_balanced"
    assert insert_args[18] == "elevated_intraday"
    assert json.loads(insert_args[19]) == ["balanced_open", "premium_sufficient"]
    assert json.loads(insert_args[20]) == ["outside_expected_move", "credit_ok"]


@pytest.mark.asyncio
async def test_save_risk_decision_updates_candidate_and_writes_risk_events(monkeypatch):
    conn = _FakeConnection()
    svc = ZeroDTEPersistence()

    monkeypatch.setattr("services.zero_dte.persistence.db", _FakeDB(conn))
    monkeypatch.setattr(svc, "ensure_schema", _noop_async)

    await svc.save_risk_decision(
        candidate_id="cand-2",
        decision=RiskDecision(
            approved=False,
            position_size=0,
            risk_budget_used_pct=0.0,
            risk_reason_codes=["max_daily_loss_hit", "event_lockout_active"],
        ),
        metadata={"engine": "policy"},
    )

    assert any("UPDATE zero_dte_candidates" in query for query, _ in conn.executed)
    assert len(conn.executemany_calls) == 1
    risk_rows = conn.executemany_calls[0][1]
    assert len(risk_rows) == 2
    assert risk_rows[0][3] == "cand-2"
    assert risk_rows[0][6] == "max_daily_loss_hit"
    assert json.loads(risk_rows[0][7]) == {"engine": "policy"}


@pytest.mark.asyncio
async def test_get_candidate_for_trade_merges_executed_position_legs(monkeypatch):
    svc = ZeroDTEPersistence()

    fetchrow = AsyncMock(return_value={"candidate_id": "cand-1", "trade_id": "trade-1"})
    fetch = AsyncMock(
        side_effect=[
            [
                {
                    "candidate_leg_id": 1,
                    "leg_id": "short_call",
                    "action": "SELL",
                    "right_type": "CALL",
                    "strike": 684.0,
                    "expiry": datetime(2026, 4, 13, tzinfo=UTC).date(),
                    "quantity": 1,
                    "option_symbol": "SPY260413C00684000",
                }
            ],
            [
                {
                    "position_leg_id": 1,
                    "leg_id": "short_call",
                    "action": "SELL",
                    "right_type": "CALL",
                    "strike": 684.0,
                    "expiry": datetime(2026, 4, 13, tzinfo=UTC).date(),
                    "quantity": 9,
                    "entry_price": 0.93,
                    "status": "open",
                }
            ],
        ]
    )

    monkeypatch.setattr("services.zero_dte.persistence.db.fetchrow", fetchrow)
    monkeypatch.setattr("services.zero_dte.persistence.db.fetch", fetch)
    monkeypatch.setattr(svc, "ensure_schema", _noop_async)

    result = await svc.get_candidate_for_trade("trade-1")

    assert result is not None
    assert result["candidate"]["candidate_id"] == "cand-1"
    assert result["legs"] == [
        {
            "candidate_leg_id": 1,
            "leg_id": "short_call",
            "action": "SELL",
            "right_type": "CALL",
            "strike": 684.0,
            "expiry": datetime(2026, 4, 13, tzinfo=UTC).date(),
            "quantity": 9,
            "option_symbol": "SPY260413C00684000",
            "position_leg_id": 1,
            "entry_price": 0.93,
            "status": "open",
        }
    ]


async def _noop_async(*args, **kwargs):
    return None
