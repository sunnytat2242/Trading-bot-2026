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

import numpy as np

from config.settings import settings
from core.events import EventType, event_bus
from core.models import Regime

logger = logging.getLogger(__name__)

_DEFAULT_VIX_FALLBACK = 20.0
_VIX_BUCKET_CALM = "CALM"
_VIX_BUCKET_NORMAL = "NORMAL"
_VIX_BUCKET_ELEVATED = "ELEVATED"
_VIX_BUCKET_STRESSED = "STRESSED"
_VIX_BUCKET_RECOVERY = "RECOVERY"
_VIX_BUCKET_CRISIS = "CRISIS"
_VIX_BUCKET_EXTREME_CRISIS = "EXTREME_CRISIS"
_VIX_BUCKET_UNKNOWN = "UNKNOWN"


# ---- Regime → model activation matrix ----
# Which ML models are active for each regime (Phase 2b will use these)

_REGIME_MODELS: dict[Regime, list[str]] = {
    Regime.TRENDING: ["model_a_momentum", "model_c_options_flow"],
    Regime.MEAN_REVERSION: ["model_d_mean_reversion", "model_c_options_flow"],
    Regime.HIGH_VOL: ["model_c_options_flow"],  # reduced activity
    Regime.LOW_VOL: ["model_a_momentum", "model_d_mean_reversion"],
    Regime.CRISIS: [],  # no trading
    Regime.UNKNOWN: [],  # no trading until classified
}

# ---- Regime → position size multiplier ----

_REGIME_SIZE_MULTIPLIER: dict[Regime, float] = {
    Regime.TRENDING: 1.0,
    Regime.MEAN_REVERSION: 0.80,
    Regime.HIGH_VOL: 0.50,
    Regime.LOW_VOL: 1.0,
    Regime.CRISIS: 0.0,  # full stop
    Regime.UNKNOWN: 0.0,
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
        # Tail of seeded daily closes for VIX trend analysis (immune to
        # intraday duplicate appends that corrupt the main deque's tail).
        self._vix_seed_tail: list[float] = []
        self._latest_vix: float | None = None
        self._last_vix_percentile: float | None = None
        self._last_vix_bucket: str = _VIX_BUCKET_UNKNOWN
        self._last_classification_reason: str = "unclassified"

        # Last classification timestamp
        self._last_classified: datetime | None = None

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
        vix: float | None,
        spy_daily_returns: list[float] | None = None,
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
        numeric_vix = self._coerce_vix(vix)

        # Update VIX history
        if numeric_vix is not None:
            self._vix_history.append(numeric_vix)
            self._latest_vix = numeric_vix

        # Need at least 20 days of VIX data for meaningful percentiles
        if len(self._vix_history) < 20:
            self._record_classification_state(
                vix_value=numeric_vix,
                vix_percentile=None,
                vix_bucket=(
                    self._absolute_vix_bucket(numeric_vix)
                    if settings.regime.use_absolute_vix_thresholds
                    else _VIX_BUCKET_UNKNOWN
                ),
                reason="insufficient_vix_history",
            )
            logger.info(f"Regime: UNKNOWN (only {len(self._vix_history)} VIX samples, need 20)")
            self._log_classification(
                chosen_regime=self._last_vix_bucket,
                mapped_regime=Regime.UNKNOWN,
                vix_value=numeric_vix,
                vix_percentile=None,
                reason="insufficient_vix_history",
            )
            return await self._set_regime(Regime.UNKNOWN)

        effective_vix = numeric_vix
        if effective_vix is None:
            effective_vix = self.get_latest_vix(default=_DEFAULT_VIX_FALLBACK)
            logger.warning(
                "Regime classifier missing VIX input; falling back to legacy logic with latest_vix=%.1f",
                effective_vix,
            )

        # Compute where the current VIX sits within recent history.
        vix_array = np.array(self._vix_history)
        vix_rank = float(np.sum(vix_array <= effective_vix) / len(vix_array) * 100)

        if settings.regime.use_absolute_vix_thresholds and numeric_vix is not None:
            return await self._classify_absolute_hybrid(
                adx=adx,
                hurst=hurst,
                vix=effective_vix,
                vix_rank=vix_rank,
                spy_daily_returns=spy_daily_returns,
            )

        return await self._classify_legacy(
            adx=adx,
            hurst=hurst,
            vix=effective_vix,
            vix_rank=vix_rank,
            spy_daily_returns=spy_daily_returns,
            reason=(
                "legacy_percentile_missing_vix_fallback"
                if numeric_vix is None
                else "legacy_percentile"
            ),
        )

    async def _classify_absolute_hybrid(
        self,
        *,
        adx: float,
        hurst: float,
        vix: float,
        vix_rank: float,
        spy_daily_returns: list[float] | None,
    ) -> Regime:
        bucket = self._absolute_vix_bucket(vix)
        reason = "absolute_threshold"

        if spy_daily_returns:
            for ret in spy_daily_returns:
                if ret < -0.03:
                    logger.warning(f"Regime: CRISIS (SPY single-day drop {ret:.2%})")
                    return await self._finalize_classification(
                        bucket=_VIX_BUCKET_CRISIS,
                        mapped_regime=Regime.CRISIS,
                        vix=vix,
                        vix_rank=vix_rank,
                        reason="absolute_threshold_spy_drop_override",
                    )

        if bucket == _VIX_BUCKET_EXTREME_CRISIS:
            return await self._finalize_classification(
                bucket=bucket,
                mapped_regime=Regime.CRISIS,
                vix=vix,
                vix_rank=vix_rank,
                reason=reason,
            )

        if bucket == _VIX_BUCKET_CRISIS:
            cfg = settings.regime
            if (
                cfg.vix_trend_downgrade_enabled
                and vix_rank < cfg.vix_trend_downgrade_max_percentile
            ):
                allows, peak, decline = self._vix_trend_allows_downgrade(vix)
                if allows:
                    logger.info(
                        "Regime: VIX trend downgrade CRISIS→HIGH_VOL (absolute) "
                        "(VIX=%.1f, peak=%.1f, decline=%.1f%%, percentile=%.0f)",
                        vix,
                        peak,
                        decline,
                        vix_rank,
                    )
                    return await self._finalize_classification(
                        bucket=_VIX_BUCKET_STRESSED,
                        mapped_regime=Regime.HIGH_VOL,
                        vix=vix,
                        vix_rank=vix_rank,
                        reason=f"{reason}_vix_trend_downgrade",
                    )

            return await self._finalize_classification(
                bucket=bucket,
                mapped_regime=Regime.CRISIS,
                vix=vix,
                vix_rank=vix_rank,
                reason=reason,
            )

        if bucket == _VIX_BUCKET_STRESSED:
            if vix_rank >= settings.regime.vix_crisis_percentile:
                if settings.regime.enable_recovery_regime:
                    return await self._finalize_classification(
                        bucket=_VIX_BUCKET_RECOVERY,
                        mapped_regime=Regime.HIGH_VOL,
                        vix=vix,
                        vix_rank=vix_rank,
                        reason="absolute_threshold_recovery",
                    )
                reason = "absolute_threshold_percentile_extreme"
            return await self._finalize_classification(
                bucket=bucket,
                mapped_regime=Regime.HIGH_VOL,
                vix=vix,
                vix_rank=vix_rank,
                reason=reason,
            )

        if bucket == _VIX_BUCKET_ELEVATED and vix_rank >= settings.regime.vix_crisis_percentile:
            return await self._finalize_classification(
                bucket=bucket,
                mapped_regime=Regime.HIGH_VOL,
                vix=vix,
                vix_rank=vix_rank,
                reason="absolute_threshold_percentile_extreme",
            )

        return await self._classify_directional_regime(
            adx=adx,
            hurst=hurst,
            vix=vix,
            vix_rank=vix_rank,
            bucket=bucket,
            reason=reason,
        )

    async def _classify_legacy(
        self,
        *,
        adx: float,
        hurst: float,
        vix: float,
        vix_rank: float,
        spy_daily_returns: list[float] | None,
        reason: str,
    ) -> Regime:
        cfg = settings.regime

        if spy_daily_returns:
            for ret in spy_daily_returns:
                if ret < -0.03:
                    logger.warning(f"Regime: CRISIS (SPY single-day drop {ret:.2%})")
                    return await self._finalize_classification(
                        bucket=_VIX_BUCKET_CRISIS,
                        mapped_regime=Regime.CRISIS,
                        vix=vix,
                        vix_rank=vix_rank,
                        reason=f"{reason}_spy_drop",
                    )

        if vix_rank >= cfg.vix_crisis_percentile:
            # VIX trend downgrade: if VIX is declining from a recent peak
            # and we are in the 90–95th band (not extreme), treat as HIGH_VOL.
            if (
                cfg.vix_trend_downgrade_enabled
                and vix_rank < cfg.vix_trend_downgrade_max_percentile
            ):
                allows, peak, decline = self._vix_trend_allows_downgrade(vix)
                if allows:
                    logger.info(
                        "Regime: VIX trend downgrade CRISIS→HIGH_VOL "
                        "(VIX=%.1f, peak=%.1f, decline=%.1f%%, percentile=%.0f)",
                        vix,
                        peak,
                        decline,
                        vix_rank,
                    )
                    return await self._finalize_classification(
                        bucket=_VIX_BUCKET_STRESSED,
                        mapped_regime=Regime.HIGH_VOL,
                        vix=vix,
                        vix_rank=vix_rank,
                        reason=f"{reason}_vix_trend_downgrade",
                    )

            logger.warning(f"Regime: CRISIS (VIX={vix:.1f} at {vix_rank:.0f}th percentile)")
            return await self._finalize_classification(
                bucket=_VIX_BUCKET_CRISIS,
                mapped_regime=Regime.CRISIS,
                vix=vix,
                vix_rank=vix_rank,
                reason=reason,
            )

        if vix_rank >= cfg.vix_high_vol_percentile:
            logger.info(f"Regime: HIGH_VOL (VIX={vix:.1f} at {vix_rank:.0f}th percentile)")
            return await self._finalize_classification(
                bucket=_VIX_BUCKET_STRESSED,
                mapped_regime=Regime.HIGH_VOL,
                vix=vix,
                vix_rank=vix_rank,
                reason=reason,
            )

        return await self._classify_directional_regime(
            adx=adx,
            hurst=hurst,
            vix=vix,
            vix_rank=vix_rank,
            bucket=_VIX_BUCKET_NORMAL,
            reason=reason,
        )

    async def _classify_directional_regime(
        self,
        *,
        adx: float,
        hurst: float,
        vix: float,
        vix_rank: float,
        bucket: str,
        reason: str,
    ) -> Regime:
        cfg = settings.regime

        if adx > cfg.adx_trending_threshold and hurst > cfg.hurst_trending_threshold:
            logger.info(f"Regime: TRENDING (ADX={adx:.1f}, Hurst={hurst:.3f})")
            return await self._finalize_classification(
                bucket=bucket,
                mapped_regime=Regime.TRENDING,
                vix=vix,
                vix_rank=vix_rank,
                reason=f"{reason}_adx_hurst_trending",
            )

        if hurst < cfg.hurst_mean_rev_threshold and adx < cfg.adx_mean_rev_threshold:
            logger.info(f"Regime: MEAN_REVERSION (ADX={adx:.1f}, Hurst={hurst:.3f})")
            return await self._finalize_classification(
                bucket=bucket,
                mapped_regime=Regime.MEAN_REVERSION,
                vix=vix,
                vix_rank=vix_rank,
                reason=f"{reason}_adx_hurst_mean_reversion",
            )

        if bucket == _VIX_BUCKET_CALM or vix_rank <= cfg.vix_low_vol_percentile:
            logger.info(f"Regime: LOW_VOL (VIX={vix:.1f} at {vix_rank:.0f}th percentile)")
            suffix = "absolute_calm" if bucket == _VIX_BUCKET_CALM else "percentile_low_vol"
            return await self._finalize_classification(
                bucket=bucket,
                mapped_regime=Regime.LOW_VOL,
                vix=vix,
                vix_rank=vix_rank,
                reason=f"{reason}_{suffix}",
            )

        if adx > cfg.adx_trending_threshold:
            logger.info(f"Regime: TRENDING (fallback — ADX={adx:.1f})")
            return await self._finalize_classification(
                bucket=bucket,
                mapped_regime=Regime.TRENDING,
                vix=vix,
                vix_rank=vix_rank,
                reason=f"{reason}_fallback_trending",
            )

        logger.info(f"Regime: LOW_VOL (fallback — ADX={adx:.1f}, Hurst={hurst:.3f})")
        return await self._finalize_classification(
            bucket=bucket,
            mapped_regime=Regime.LOW_VOL,
            vix=vix,
            vix_rank=vix_rank,
            reason=f"{reason}_fallback_low_vol",
        )

    async def _finalize_classification(
        self,
        *,
        bucket: str,
        mapped_regime: Regime,
        vix: float | None,
        vix_rank: float | None,
        reason: str,
    ) -> Regime:
        self._record_classification_state(
            vix_value=vix,
            vix_percentile=vix_rank,
            vix_bucket=bucket,
            reason=reason,
        )
        self._log_classification(
            chosen_regime=bucket,
            mapped_regime=mapped_regime,
            vix_value=vix,
            vix_percentile=vix_rank,
            reason=reason,
        )
        return await self._set_regime(mapped_regime)

    def _record_classification_state(
        self,
        *,
        vix_value: float | None,
        vix_percentile: float | None,
        vix_bucket: str,
        reason: str,
    ) -> None:
        if vix_value is not None:
            self._latest_vix = vix_value
        self._last_vix_percentile = vix_percentile
        self._last_vix_bucket = vix_bucket
        self._last_classification_reason = reason

    def _log_classification(
        self,
        *,
        chosen_regime: str,
        mapped_regime: Regime,
        vix_value: float | None,
        vix_percentile: float | None,
        reason: str,
    ) -> None:
        log_fn = logger.warning if mapped_regime == Regime.CRISIS else logger.info
        vix_text = "n/a" if vix_value is None else f"{vix_value:.1f}"
        percentile_text = "n/a" if vix_percentile is None else f"{vix_percentile:.0f}"
        log_fn(
            "Regime classification: regime=%s mapped_regime=%s vix=%s percentile=%s reason=%s",
            chosen_regime,
            mapped_regime.value,
            vix_text,
            percentile_text,
            reason,
        )

    def _vix_trend_allows_downgrade(self, current_vix: float) -> tuple[bool, float, float]:
        """Check if VIX is declining from its recent peak (CRISIS→HIGH_VOL).

        Uses the seeded daily-close buffer — not the percentile deque — so
        intraday duplicate readings cannot corrupt the comparison.

        Returns:
            (allows_downgrade, peak_vix, decline_pct)
        """
        cfg = settings.regime
        lookback = cfg.vix_trend_downgrade_lookback

        if len(self._vix_seed_tail) < lookback:
            return False, 0.0, 0.0

        # Peak of the last N daily closes (pre-today).
        recent_closes = self._vix_seed_tail[-lookback:]
        peak = max(recent_closes)

        if peak <= 0:
            return False, 0.0, 0.0

        decline_pct = (peak - current_vix) / peak * 100
        allows = decline_pct >= cfg.vix_trend_downgrade_min_decline_pct
        return allows, peak, decline_pct

    def _absolute_vix_bucket(self, vix: float | None) -> str:
        if vix is None or vix <= 0:
            return _VIX_BUCKET_UNKNOWN

        cfg = settings.regime
        if vix > cfg.vix_extreme_crisis_threshold:
            return _VIX_BUCKET_EXTREME_CRISIS
        if vix > cfg.vix_crisis_threshold:
            return _VIX_BUCKET_CRISIS
        if vix >= cfg.vix_elevated_threshold:
            return _VIX_BUCKET_STRESSED
        if vix >= cfg.vix_normal_threshold:
            return _VIX_BUCKET_ELEVATED
        if vix >= cfg.vix_calm_threshold:
            return _VIX_BUCKET_NORMAL
        return _VIX_BUCKET_CALM

    @staticmethod
    def _coerce_vix(value: float | None) -> float | None:
        if value is None:
            return None
        try:
            numeric = float(value)
        except (TypeError, ValueError):
            return None
        return numeric if numeric > 0 else None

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

            await event_bus.publish(
                EventType.REGIME_CHANGED,
                {
                    "old": old_regime,
                    "new": new_regime,
                    "timestamp": self._last_classified,
                    "active_models": self.get_active_models(),
                    "size_multiplier": self.get_position_size_multiplier(),
                },
            )

        return self._current_regime

    async def daily_reset(self) -> None:
        """Called at midnight ET — refresh cached daily VIX history when available."""
        refreshed = self.refresh_vix_history_from_cache()
        logger.info(
            "Regime classifier daily reset (current: %s, refreshed_vix_history=%s)",
            self._current_regime.value,
            refreshed,
        )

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
        # Keep the last 10 daily closes for VIX trend analysis.
        # This buffer is NOT corrupted by intraday classify() calls.
        self._vix_seed_tail = [v for v in vix_values[-10:] if v > 0]
        logger.info(f"Seeded VIX history with {len(self._vix_history)} values")

    def refresh_vix_history_from_cache(self, csv_path: Path | None = None) -> bool:
        """Reload cached VIX daily closes from disk.

        Returns True when cache data was available and the classifier was reseeded.
        """
        vix_values = load_cached_vix_history(csv_path)
        if not vix_values:
            logger.warning("Regime classifier daily reset could not refresh VIX cache")
            return False
        self.seed_vix_history(vix_values[-252:])
        return True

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
            "latest_vix": self._latest_vix,
            "vix_percentile": self._last_vix_percentile,
            "vix_bucket": self._last_vix_bucket,
            "classification_reason": self._last_classification_reason,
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
