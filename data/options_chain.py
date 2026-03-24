"""
Options chain retrieval — fetches chains from IBKR, computes Greeks locally.

IBKR has a 100-line data limit. Streaming per-strike Greeks burns lines fast.
Learned from PyOptionTrader: fetch ONE ATM snapshot to extract IV, then compute
all Greeks locally via Black-Scholes-Merton (py_vollib). Saves ~10 data lines
per trade evaluation.

Usage:
    from data.options_chain import get_chain, select_strikes, get_greeks
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional

from ib_insync import Contract, Option

from config.settings import settings
from core.models import OptionType, Direction
from strategy.options_policy import resolve_options_policy

logger = logging.getLogger(__name__)


def _resolve_active_option_chain_profile() -> dict[str, float | int]:
    if settings.trade_mode == "options":
        policy = resolve_options_policy(settings_obj=settings)
        return {
            "min_dte": policy.min_dte,
            "max_dte": policy.max_dte,
            "preferred_dte_min": policy.preferred_dte_min,
            "preferred_dte_max": policy.preferred_dte_max,
            "delta_min": policy.delta_min,
            "delta_max": policy.delta_max,
            "target_delta": policy.target_delta,
        }

    return {
        "min_dte": settings.options.min_dte,
        "max_dte": settings.options.preferred_dte_max,
        "preferred_dte_min": settings.options.preferred_dte_min,
        "preferred_dte_max": settings.options.preferred_dte_max,
        "delta_min": settings.options.delta_min,
        "delta_max": settings.options.delta_max,
        "target_delta": (settings.options.delta_min + settings.options.delta_max) / 2,
    }


# ---- Greeks computation via py_vollib (Black-Scholes-Merton) ----

try:
    from py_vollib.black_scholes_merton import black_scholes_merton as bsm_price
    from py_vollib.black_scholes_merton.greeks.analytical import (
        delta as bsm_delta,
        gamma as bsm_gamma,
        theta as bsm_theta,
        vega as bsm_vega,
    )
    from py_vollib.black_scholes_merton.implied_volatility import (
        implied_volatility as bsm_iv,
    )
    _HAS_VOLLIB = True
except ImportError:
    _HAS_VOLLIB = False
    logger.error("py_vollib not installed — local Greeks computation unavailable")


# ---- Data structures ----

@dataclass
class GreeksResult:
    """BSM Greeks computed locally (no IBKR data lines needed)."""
    iv: float = 0.0
    delta: float = 0.0
    gamma: float = 0.0
    theta: float = 0.0
    vega: float = 0.0


@dataclass
class OptionChainEntry:
    """Single option contract in a chain with locally computed Greeks."""
    expiry: date
    strike: float
    option_type: OptionType
    dte: int
    contract: Optional[Contract] = None  # ib_insync Contract object
    # Locally computed (populated by select_strikes or compute_greeks)
    greeks: GreeksResult = field(default_factory=GreeksResult)


# ---- Core functions ----

def get_greeks(
    strike: float,
    underlying_price: float,
    iv: float,
    dte: int,
    option_type: OptionType,
    risk_free_rate: float = 0.045,
    dividend_yield: float = 0.0,
) -> GreeksResult:
    """
    Compute BSM Greeks locally using py_vollib.

    No IBKR data lines consumed. This is the key insight from PyOptionTrader —
    extract IV once, compute everything else locally for all strikes.

    Args:
        strike: Option strike price
        underlying_price: Current price of the underlying
        iv: Implied volatility (annualized, e.g. 0.25 = 25%)
        dte: Days to expiration
        option_type: CALL or PUT
        risk_free_rate: Risk-free rate (default ~4.5% current T-bill)
        dividend_yield: Continuous dividend yield (default 0)

    Returns:
        GreeksResult with delta, gamma, theta, vega
    """
    if not _HAS_VOLLIB:
        logger.error("py_vollib unavailable — returning zero Greeks")
        return GreeksResult()

    if dte <= 0 or iv <= 0 or underlying_price <= 0 or strike <= 0:
        return GreeksResult(iv=iv)

    flag = "c" if option_type == OptionType.CALL else "p"
    t = dte / 365.0  # time to expiry in years
    S = underlying_price
    K = strike
    r = risk_free_rate
    q = dividend_yield

    try:
        d = bsm_delta(flag, S, K, t, r, iv, q)
        g = bsm_gamma(flag, S, K, t, r, iv, q)
        th = bsm_theta(flag, S, K, t, r, iv, q)
        v = bsm_vega(flag, S, K, t, r, iv, q)

        return GreeksResult(
            iv=iv,
            delta=round(d, 6),
            gamma=round(g, 6),
            theta=round(th, 6),
            vega=round(v, 6),
        )
    except Exception as e:
        logger.warning(f"Greeks computation failed for K={K}, S={S}, IV={iv}: {e}")
        return GreeksResult(iv=iv)


def compute_iv_from_price(
    option_price: float,
    underlying_price: float,
    strike: float,
    dte: int,
    option_type: OptionType,
    risk_free_rate: float = 0.045,
    dividend_yield: float = 0.0,
) -> float:
    """
    Back out implied volatility from an option's market price.

    Used when IBKR doesn't provide IV directly (snapshot mode).
    """
    if not _HAS_VOLLIB:
        return 0.0

    if option_price <= 0 or dte <= 0 or underlying_price <= 0 or strike <= 0:
        return 0.0

    flag = "c" if option_type == OptionType.CALL else "p"
    t = dte / 365.0

    try:
        iv = bsm_iv(
            option_price, underlying_price, strike, t,
            risk_free_rate, dividend_yield, flag,
        )
        return round(iv, 6) if iv and not math.isnan(iv) else 0.0
    except Exception as e:
        logger.debug(f"IV extraction failed: {e}")
        return 0.0


async def get_chain(
    ticker: str,
    dte_range: Optional[tuple[int, int]] = None,
) -> list[OptionChainEntry]:
    """
    Fetch available option chain from IBKR and filter by DTE.

    Uses reqSecDefOptParams() which is FREE — no data lines consumed.

    Args:
        ticker: Underlying symbol (e.g., "AAPL")
        dte_range: (min_dte, max_dte) tuple, defaults to settings

    Returns:
        List of OptionChainEntry with contracts but Greeks at 0 (not yet computed)
    """
    from data.ibkr_connector import ibkr

    if dte_range is None:
        profile = _resolve_active_option_chain_profile()
        dte_range = (
            int(profile["min_dte"]),
            int(profile["max_dte"]),
        )

    min_dte, max_dte = dte_range
    today = date.today()

    try:
        # reqSecDefOptParams is free — no data lines
        underlying = Contract()
        underlying.symbol = ticker
        underlying.secType = "STK"
        underlying.exchange = "SMART"
        underlying.currency = "USD"

        chains = await ibkr.ib.reqSecDefOptParamsAsync(
            underlyingSymbol=ticker,
            futFopExchange="",
            underlyingSecType="STK",
            underlyingConId=0,
        )

        if not chains:
            logger.warning(f"No option chains found for {ticker}")
            return []

        # Find the SMART exchange chain (most liquid)
        chain = None
        for c in chains:
            if c.exchange == "SMART":
                chain = c
                break
        if chain is None:
            chain = chains[0]  # fallback to first available

        entries: list[OptionChainEntry] = []
        for expiry_str in sorted(chain.expirations):
            # Parse YYYYMMDD format
            exp_date = date(
                int(expiry_str[:4]),
                int(expiry_str[4:6]),
                int(expiry_str[6:8]),
            )
            dte = (exp_date - today).days

            if dte < min_dte or dte > max_dte:
                continue

            for strike in sorted(chain.strikes):
                for opt_type in [OptionType.CALL, OptionType.PUT]:
                    right = "C" if opt_type == OptionType.CALL else "P"
                    contract = Option(
                        ticker, expiry_str, strike, right, "SMART"
                    )
                    entries.append(OptionChainEntry(
                        expiry=exp_date,
                        strike=strike,
                        option_type=opt_type,
                        dte=dte,
                        contract=contract,
                    ))

        logger.info(
            f"Chain for {ticker}: {len(entries)} contracts "
            f"({len(chain.expirations)} expiries, DTE {min_dte}-{max_dte})"
        )
        return entries

    except Exception as e:
        logger.error(f"Failed to fetch chain for {ticker}: {e}")
        return []


async def _extract_atm_iv(
    ticker: str,
    underlying_price: float,
    expiry: date,
    option_type: OptionType = OptionType.CALL,
) -> float:
    """
    Fetch ONE ATM option snapshot and extract IV.

    Uses 1 data line briefly (snapshot mode auto-cancels).
    This is the key efficiency trick — get IV once, compute all Greeks locally.
    """
    from data.ibkr_connector import ibkr

    # Find ATM strike (closest to underlying price, round to standard strike interval)
    strike = round(underlying_price)
    # For high-priced stocks, round to nearest 5
    if underlying_price > 100:
        strike = round(underlying_price / 5) * 5
    elif underlying_price > 50:
        strike = round(underlying_price / 2.5) * 2.5

    right = "C" if option_type == OptionType.CALL else "P"
    expiry_str = expiry.strftime("%Y%m%d")
    contract = Option(ticker, expiry_str, strike, right, "SMART")

    try:
        # Snapshot mode — gets one quote then auto-cancels. 1 data line, briefly.
        ticker_obj = ibkr.ib.reqMktData(contract, snapshot=True)
        for _ in range(50):  # 5 seconds max
            await asyncio.sleep(0.1)
            if ticker_obj.modelGreeks and ticker_obj.modelGreeks.impliedVol:
                iv = ticker_obj.modelGreeks.impliedVol
                ibkr.ib.cancelMktData(contract)
                logger.info(f"ATM IV for {ticker} {expiry}: {iv:.4f} (from IBKR model)")
                return iv

        # Fallback: back out IV from mid price
        ibkr.ib.cancelMktData(contract)
        if ticker_obj.bid and ticker_obj.ask and ticker_obj.bid > 0:
            mid = (ticker_obj.bid + ticker_obj.ask) / 2
            dte = (expiry - date.today()).days
            iv = compute_iv_from_price(
                mid, underlying_price, strike, dte, option_type
            )
            if iv > 0:
                logger.info(f"ATM IV for {ticker} {expiry}: {iv:.4f} (backed out from mid)")
                return iv

        logger.warning(f"Could not extract IV for {ticker} {expiry}")
        return 0.0

    except Exception as e:
        logger.error(f"ATM IV extraction failed for {ticker}: {e}")
        return 0.0


async def select_strikes(
    chain: list[OptionChainEntry],
    ticker: str,
    underlying_price: float,
    direction: Direction,
    target_delta: Optional[float] = None,
    n: int = 5,
) -> list[OptionChainEntry]:
    """
    Select the best strikes from a chain using locally computed Greeks.

    Fetches ATM IV once per expiry, then computes delta for ALL strikes locally.
    This saves ~10 data lines compared to streaming Greeks per-strike.

    Args:
        chain: Output from get_chain()
        ticker: Underlying symbol (for ATM IV extraction)
        underlying_price: Current underlying price
        direction: LONG (calls) or SHORT (puts)
        target_delta: Target absolute delta (default from settings)
        n: Number of best candidates to return

    Returns:
        Top n OptionChainEntry objects sorted by proximity to target_delta,
        with Greeks populated.
    """
    if target_delta is None:
        target_delta = float(_resolve_active_option_chain_profile()["target_delta"])

    profile = _resolve_active_option_chain_profile()
    delta_min = float(profile["delta_min"])
    delta_max = float(profile["delta_max"])

    # Filter to the right option type
    opt_type = OptionType.CALL if direction == Direction.LONG else OptionType.PUT
    filtered = [e for e in chain if e.option_type == opt_type]

    if not filtered:
        return []

    # Get unique expiries and extract IV for each (1 data line per expiry)
    expiries = sorted(set(e.expiry for e in filtered))
    iv_by_expiry: dict[date, float] = {}

    for expiry in expiries:
        iv = await _extract_atm_iv(ticker, underlying_price, expiry, opt_type)
        if iv > 0:
            iv_by_expiry[expiry] = iv
        else:
            logger.warning(f"Skipping expiry {expiry} — no IV available")

    # Compute Greeks for each entry locally
    candidates: list[OptionChainEntry] = []
    for entry in filtered:
        iv = iv_by_expiry.get(entry.expiry, 0)
        if iv <= 0:
            continue

        greeks = get_greeks(
            strike=entry.strike,
            underlying_price=underlying_price,
            iv=iv,
            dte=entry.dte,
            option_type=entry.option_type,
        )
        entry.greeks = greeks

        # Filter by delta range
        abs_delta = abs(greeks.delta)
        if delta_min <= abs_delta <= delta_max:
            candidates.append(entry)

    # Sort by proximity to target delta
    candidates.sort(key=lambda e: abs(abs(e.greeks.delta) - target_delta))

    logger.info(
        f"Selected {min(n, len(candidates))}/{len(filtered)} strikes for {ticker} "
        f"(target delta={target_delta}, range={delta_min}-{delta_max})"
    )
    return candidates[:n]
