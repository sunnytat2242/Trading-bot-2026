"""
Regime classifier (Rule 9) — determines market regime before any trade.

Rules-based classifier using ADX, Hurst exponent, VIX percentile, and
SPY returns. This is the Phase 1 implementation — Phase 2b adds an ML model
trained on these features.

Regimes:
    CRISIS:          VIX >= 90th pctl OR SPY single-day drop > 3%  → full stop
    HIGH_VOL:        VIX 70-89th pctl                              → reduced size
    TRENDING:        ADX > 25 AND Hurst > 0.55                    → full models
    MEAN_REVERSION:  Hurst < 0.45 AND ADX < 20                    → reversal models
    LOW_VOL:         VIX < 20th pctl                               → full models
    UNKNOWN:         insufficient data                             → no trading

Learned from Freqtrade FreqAI — start with rules-based, upgrade to ML when
you have enough paper trade data.

Usage:
    from strategy.regime_classifier import regime_classifier
"""

from __future__ import annotations

import csv
import logging
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Optional

import numpy as np

from config.settings import settings
from core.events import event_bus, EventType
from core.models import Regime

logger = logging.getLogger(__name__)

_DEFAULT_VIX_FALLBACK = 20.0


# ---- Regime → model activation matrix ----
# Which ML models are active for each regime (Phase 2b will use these)

_REGIME_MODELS: dict[Regime, list[str]] = {
    Regime.TRENDING:        ["model_a_momentum", "model_c_options_flow"],
    Regime.MEAN_REVERSION:  ["model_d_mean_reversion", "model_c_options_flow"],
    Regime.HIGH_VOL:        ["model_c_options_flow"],  # reduced activity
    Regime.LOW_VOL:         ["model_a_momentum", "model_d_mean_reversion"],
    Regime.CRISIS:          [],  # no trading
    Regime.UNKNOWN:         [],  # no trading until classified
}

# ---- Regime → position size multiplier ----

_REGIME_SIZE_MULTIPLIER: dict[Regime, float] = {
    Regime.TRENDING:        1.0,
    Regime.MEAN_REVERSION:  0.80,
    Regime.HIGH_VOL:        0.50,
    Regime.LOW_VOL:         1.0,
    Regime.CRISIS:          0.0,   # full stop
    Regime.UNKNOWN:         0.0,
}


class RegimeClassifier:
    """
    Market regime classifier using technical indicators and VIX.

    Maintains rolling VIX history for percentile computation.
    Publishes REGIME_CHANGED event on transitions.
    """

    def __init__(self):
        self._current_regime: Regime = Regime.UNKNOWN
        self._previous_regime: Regime = Regime.UNKNOWN

        # Rolling VIX history for percentile computation (252 trading days = 1 year)
        self._vix_history: deque[float] = deque(maxlen=252)
        self._latest_vix: Optional[float] = None

        # Last classification timestamp
        self._last_classified: Optional[datetime] = None

    @property
    def current_regime(self) -> Regime:
        return self._current_regime

    @property
    def previous_regime(self) -> Regime:
        return self._previous_regime

    def get_active_models(self) -> list[str]:
        """Return which ML models should be active for the current regime."""
        return _REGIME_MODELS.get(self._current_regime, [])

    def get_position_size_multiplier(self) -> float:
        """Return position size multiplier for the current regime."""
        return _REGIME_SIZE_MULTIPLIER.get(self._current_regime, 0.0)

    def is_trading_allowed(self) -> bool:
        """True if current regime allows any trading."""
        return self._current_regime not in (Regime.CRISIS, Regime.UNKNOWN)

    async def classify(
        self,
        adx: float,
        hurst: float,
        vix: float,
        spy_daily_returns: Optional[list[float]] = None,
    ) -> Regime:
        """
        Classify current market regime.

        Priority order (highest first):
            1. CRISIS — overrides everything
            2. HIGH_VOL
            3. TRENDING
            4. MEAN_REVERSION
            5. LOW_VOL
            6. Fallback

        Args:
            adx: Current ADX(14) value
            hurst: Current Hurst exponent
            vix: Current VIX level
            spy_daily_returns: Recent daily returns for SPY (for crash detection)

        Returns:
            The classified Regime
        """
        # Update VIX history
        if vix > 0:
            self._vix_history.append(vix)
            self._latest_vix = vix

        # Need at least 20 days of VIX data for meaningful percentiles
        if len(self._vix_history) < 20:
            logger.info(
                f"Regime: UNKNOWN (only {len(self._vix_history)} VIX samples, need 20)"
            )
            return await self._set_regime(Regime.UNKNOWN)

        # Compute VIX percentile
        vix_array = np.array(self._vix_history)
        vix_percentile = float(np.percentile(vix_array, 0))  # placeholder
        # Actually: what percentile is the CURRENT vix in the history?
        vix_rank = float(np.sum(vix_array <= vix) / len(vix_array) * 100)

        cfg = settings.regime

        # ---- 1. CRISIS check (highest priority) ----
        if vix_rank >= cfg.vix_crisis_percentile:
            logger.warning(f"Regime: CRISIS (VIX={vix:.1f} at {vix_rank:.0f}th percentile)")
            return await self._set_regime(Regime.CRISIS)

        if spy_daily_returns:
            for ret in spy_daily_returns:
                if ret < -0.03:  # SPY down > 3% in a single day
                    logger.warning(
                        f"Regime: CRISIS (SPY single-day drop {ret:.2%})"
                    )
                    return await self._set_regime(Regime.CRISIS)

        # ---- 2. HIGH_VOL check ----
        if vix_rank >= cfg.vix_high_vol_percentile:
            logger.info(f"Regime: HIGH_VOL (VIX={vix:.1f} at {vix_rank:.0f}th percentile)")
            return await self._set_regime(Regime.HIGH_VOL)

        # ---- 3. TRENDING check ----
        if adx > cfg.adx_trending_threshold and hurst > cfg.hurst_trending_threshold:
            logger.info(f"Regime: TRENDING (ADX={adx:.1f}, Hurst={hurst:.3f})")
            return await self._set_regime(Regime.TRENDING)

        # ---- 4. MEAN_REVERSION check ----
        if hurst < cfg.hurst_mean_rev_threshold and adx < cfg.adx_mean_rev_threshold:
            logger.info(f"Regime: MEAN_REVERSION (ADX={adx:.1f}, Hurst={hurst:.3f})")
            return await self._set_regime(Regime.MEAN_REVERSION)

        # ---- 5. LOW_VOL check ----
        if vix_rank <= cfg.vix_low_vol_percentile:
            logger.info(f"Regime: LOW_VOL (VIX={vix:.1f} at {vix_rank:.0f}th percentile)")
            return await self._set_regime(Regime.LOW_VOL)

        # ---- 6. Fallback ----
        # Strong ADX alone still suggests trending
        if adx > cfg.adx_trending_threshold:
            logger.info(f"Regime: TRENDING (fallback — ADX={adx:.1f})")
            return await self._set_regime(Regime.TRENDING)

        # Conservative default
        logger.info(f"Regime: LOW_VOL (fallback — ADX={adx:.1f}, Hurst={hurst:.3f})")
        return await self._set_regime(Regime.LOW_VOL)

    async def _set_regime(self, new_regime: Regime) -> Regime:
        """Update regime and publish event if changed."""
        if new_regime != self._current_regime:
            self._previous_regime = self._current_regime
            old_regime = self._current_regime
            self._current_regime = new_regime
            self._last_classified = datetime.utcnow()

            logger.info(
                f"Regime change: {old_regime.value} → {new_regime.value} | "
                f"Models: {self.get_active_models()} | "
                f"Size multiplier: {self.get_position_size_multiplier()}"
            )

            await event_bus.publish(EventType.REGIME_CHANGED, {
                "old": old_regime,
                "new": new_regime,
                "timestamp": self._last_classified,
                "active_models": self.get_active_models(),
                "size_multiplier": self.get_position_size_multiplier(),
            })

        return self._current_regime

    async def daily_reset(self) -> None:
        """Called at midnight ET — resets per-day state (not VIX history)."""
        logger.info(f"Regime classifier daily reset (current: {self._current_regime.value})")

    def seed_vix_history(self, vix_values: list[float]) -> None:
        """
        Seed VIX history from database on startup.

        Call this at boot with the last 252 trading days of VIX closes
        so percentile computation works from day one.
        """
        self._vix_history.clear()
        for v in vix_values:
            if v > 0:
                self._vix_history.append(v)
                self._latest_vix = v
        logger.info(f"Seeded VIX history with {len(self._vix_history)} values")

    def get_latest_vix(self, default: float = _DEFAULT_VIX_FALLBACK) -> float:
        """Return the latest known VIX close."""
        return self._latest_vix if self._latest_vix is not None else default

    def get_status(self) -> dict:
        """Return current regime status for dashboard/monitoring."""
        return {
            "regime": self._current_regime.value,
            "previous": self._previous_regime.value,
            "last_classified": self._last_classified.isoformat() if self._last_classified else None,
            "vix_history_length": len(self._vix_history),
            "active_models": self.get_active_models(),
            "size_multiplier": self.get_position_size_multiplier(),
            "trading_allowed": self.is_trading_allowed(),
        }


def load_cached_vix_history(csv_path: Path | None = None) -> list[float]:
    """Load cached VIX closes from CSV."""
    path = csv_path or Path(__file__).parent.parent / "data" / "vix_history.csv"
    if not path.exists():
        return []

    with path.open() as handle:
        values: list[float] = []
        for row in csv.DictReader(handle):
            close = row.get("close")
            if not close:
                continue
            try:
                values.append(float(close))
            except (TypeError, ValueError):
                continue
        return values


def seed_classifier_from_cached_vix(
    classifier: RegimeClassifier,
    csv_path: Path | None = None,
) -> float:
    """Seed a classifier from cached VIX history and return the latest VIX close."""
    vix_values = load_cached_vix_history(csv_path)
    if not vix_values:
        return _DEFAULT_VIX_FALLBACK

    classifier.seed_vix_history(vix_values[-252:])
    return vix_values[-1]


# ---- Singleton ----
regime_classifier = RegimeClassifier()
