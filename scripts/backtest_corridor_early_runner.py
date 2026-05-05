#!/usr/bin/env python
"""Replay Corridor mark log lines and simulate the early-runner trailing stop.

Given the engines/index_reaction logs, this script:
  1) Splits the stream of `Corridor mark` lines into trades, delimited by
     `Corridor closed` lines.
  2) For each trade, recomputes entry_credit and the per-tick profit_capture
     in dollars (matching runtime.py's formula:
       current_pnl = entry_credit - debit_total * 100
       profit_capture = current_pnl / entry_credit).
  3) Simulates the proposed early-runner: when peak_capture so far reaches
     `activation_pct` AND the current tick's capture has fallen by at least
     `giveback_pct` from the peak, exit at the current tick's pnl.
  4) Compares the simulated total P&L against the actual realized P&L sum
     across all trades, for a grid of (activation, giveback) settings.

The early tier only governs trades whose peak never reached the +50% runner
activation; trades that crossed +50% are left untouched (the existing +50%
runner owns them). This matches the runtime guard.

Usage:
    python scripts/backtest_corridor_early_runner.py \
        logs/index_reaction.log.1 logs/index_reaction.log
"""

from __future__ import annotations

import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

# Matches both the new (debit_total / debit_per_condor / qty) and the older
# (debit only) mark formats. Capture extraction relies on the trailing
# capture=±N% — debit and pnl come from named groups when present.
_NEW_MARK_RE = re.compile(
    r"^(?P<ts>\S+ \S+).*Corridor mark trade=\S+ "
    r"debit_total=(?P<debit>[\d.]+) debit_per_condor=[\d.]+ qty=(?P<qty>\d+) "
    r"pnl=(?P<pnl>[+-]?[\d.]+) capture=(?P<capture>[+-]?\d+)%"
)
_OLD_MARK_RE = re.compile(
    r"^(?P<ts>\S+ \S+).*Corridor mark trade=\S+ "
    r"debit=(?P<debit>[\d.]+) "
    r"pnl=(?P<pnl>[+-]?[\d.]+) capture=(?P<capture>[+-]?\d+)%"
)
_CLOSE_RE = re.compile(
    r"^(?P<ts>\S+ \S+).*Corridor closed trade=\S+ "
    r"reason=(?P<reason>\S+) "
    r"exit_debit=(?P<exit_debit>[\d.]+) "
    r"realized_pnl=(?P<realized_pnl>[+-]?[\d.]+)"
)


@dataclass
class Mark:
    ts: str
    debit: float  # debit_total in dollars (debit_to_close * 100)
    pnl: float  # current_pnl in dollars
    qty: int  # contracts
    capture_pct: int  # logged capture percent (rounded)
    capture: float = field(init=False)  # reconstructed fractional capture

    def __post_init__(self) -> None:
        # entry_credit = pnl + debit  (since current_pnl = entry_credit - debit)
        # The reconstructed entry_credit may differ tick-to-tick by ~$25 due to
        # rounding of debit to $0.01 — we use a per-trade entry_credit picked
        # from the first tick (or median) for consistency.
        self.capture = float(self.capture_pct) / 100.0


@dataclass
class Trade:
    marks: list[Mark]
    close_reason: str
    realized_pnl: float
    close_ts: str

    @property
    def entry_credit(self) -> float:
        # Use the median reconstructed entry_credit across marks for robustness.
        # Each mark gives entry_credit ≈ pnl + debit, but each is rounded at
        # the source so any single mark may differ by ±$0.01. The median is the
        # safest aggregate across the rounding error band.
        if not self.marks:
            return 0.0
        candidates = sorted(m.pnl + m.debit for m in self.marks)
        return candidates[len(candidates) // 2]


def parse_log(path: Path) -> list[Trade]:
    """Parse a single log file into a list of Trades, in order."""
    trades: list[Trade] = []
    open_marks: list[Mark] = []
    for line in path.read_text(errors="replace").splitlines():
        m = _NEW_MARK_RE.search(line)
        if m:
            qty = int(m.group("qty"))
            open_marks.append(
                Mark(
                    ts=m.group("ts"),
                    debit=float(m.group("debit")) * 100.0,  # debit_total -> dollars
                    pnl=float(m.group("pnl")),
                    qty=qty,
                    capture_pct=int(m.group("capture")),
                )
            )
            continue
        m = _OLD_MARK_RE.search(line)
        if m:
            open_marks.append(
                Mark(
                    ts=m.group("ts"),
                    # Old format prints per-contract debit and (typically) qty=1.
                    # Treat as total dollars — reconstructed entry_credit will
                    # be self-consistent for the trade.
                    debit=float(m.group("debit")) * 100.0,
                    pnl=float(m.group("pnl")),
                    qty=1,
                    capture_pct=int(m.group("capture")),
                )
            )
            continue
        c = _CLOSE_RE.search(line)
        if c:
            if open_marks:
                trades.append(
                    Trade(
                        marks=open_marks,
                        close_reason=c.group("reason"),
                        realized_pnl=float(c.group("realized_pnl")),
                        close_ts=c.group("ts"),
                    )
                )
            open_marks = []
    return trades


def simulate_early_runner(
    trade: Trade,
    *,
    activation: float,
    giveback: float,
    runner_activation: float = 0.50,
) -> tuple[float, str, str | None]:
    """Return (sim_pnl, sim_reason, sim_ts).

    The simulated P&L is computed from the reconstructed entry_credit and the
    logged capture at the exit tick. We use the capture column (which is what
    the runtime checks) rather than re-deriving from the tick's pnl/debit.

    sim_reason is one of:
      - "early_runner"      — early tier fired, exited at sim_ts
      - "actual"            — early tier never fired or peak crossed +50%;
                              keep the actual realized_pnl
    """
    entry_credit = trade.entry_credit
    if entry_credit <= 0:
        return trade.realized_pnl, "actual", None

    peak = float("-inf")
    for mark in trade.marks:
        capture = mark.capture
        peak = max(peak, capture)
        # Once the peak crosses the +50% runner activation, the early tier
        # surrenders ownership for the rest of this trade — match runtime.
        if peak >= runner_activation:
            return trade.realized_pnl, "actual", None
        if peak >= activation and capture <= peak - giveback:
            sim_pnl = round(capture * entry_credit, 2)
            return sim_pnl, "early_runner", mark.ts
    return trade.realized_pnl, "actual", None


def simulate_grid(trades: list[Trade]) -> None:
    grid: list[tuple[float, float]] = [
        (0.10, 0.05),
        (0.10, 0.07),
        (0.10, 0.10),
        (0.12, 0.05),
        (0.15, 0.05),
        (0.15, 0.07),
        (0.15, 0.10),
        (0.20, 0.05),
        (0.20, 0.07),
        (0.20, 0.10),
        (0.25, 0.10),
        (0.30, 0.10),
    ]
    actual_total = sum(t.realized_pnl for t in trades)
    print(f"baseline (no early runner): n_trades={len(trades)} total_pnl=${actual_total:+,.2f}")
    print()
    print(
        f"{'activation':>10} {'giveback':>9} {'fired':>5} {'sim_total':>12} "
        f"{'delta':>10} {'helped':>6} {'hurt':>5}"
    )
    for activation, giveback in grid:
        sim_total = 0.0
        fired = 0
        helped = 0
        hurt = 0
        for trade in trades:
            sim_pnl, reason, _ = simulate_early_runner(
                trade, activation=activation, giveback=giveback
            )
            sim_total += sim_pnl
            if reason == "early_runner":
                fired += 1
                if sim_pnl > trade.realized_pnl + 0.01:
                    helped += 1
                elif sim_pnl < trade.realized_pnl - 0.01:
                    hurt += 1
        delta = sim_total - actual_total
        print(
            f"{activation:>10.2f} {giveback:>9.2f} {fired:>5d} "
            f"${sim_total:>+11,.2f} ${delta:>+9,.2f} {helped:>6d} {hurt:>5d}"
        )


def per_trade_breakdown(trades: list[Trade], activation: float, giveback: float) -> None:
    print()
    print(f"per-trade breakdown @ activation={activation:.2f} giveback={giveback:.2f}")
    print(f"{'date':>20} {'reason':>12} {'actual':>10} {'sim':>10} {'delta':>10}")
    for trade in trades:
        sim_pnl, sim_reason, sim_ts = simulate_early_runner(
            trade, activation=activation, giveback=giveback
        )
        delta = sim_pnl - trade.realized_pnl
        date = trade.close_ts.split()[0]
        marker = "*" if sim_reason == "early_runner" else " "
        print(
            f"{date:>20} {sim_reason:>12} ${trade.realized_pnl:>+9,.2f} "
            f"${sim_pnl:>+9,.2f} ${delta:>+9,.2f}{marker}"
        )


def main() -> None:
    args = sys.argv[1:] or [
        "logs/index_reaction.log.1",
        "logs/index_reaction.log",
    ]
    trades: list[Trade] = []
    for arg in args:
        path = Path(arg)
        if not path.exists():
            print(f"missing log file: {arg}", file=sys.stderr)
            sys.exit(2)
        trades.extend(parse_log(path))
    if not trades:
        print("no closed trades found in logs", file=sys.stderr)
        sys.exit(1)
    simulate_grid(trades)
    # Show the breakdown for a configuration of interest.
    per_trade_breakdown(trades, activation=0.10, giveback=0.05)
    per_trade_breakdown(trades, activation=0.15, giveback=0.05)


if __name__ == "__main__":
    main()
