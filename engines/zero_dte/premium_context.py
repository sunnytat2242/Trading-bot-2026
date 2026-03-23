from __future__ import annotations

from engines.zero_dte.models import PremiumContext


class ZeroDTEPremiumContextEngine:
    """Translate VIX/VIX1D into a narrow 0DTE tradability view."""

    def evaluate(self, vix: float | None, vix1d: float | None) -> PremiumContext:
        reason_codes: list[str] = []

        if vix is None or vix1d is None:
            return PremiumContext(
                premium_state="unknown",
                allow_0dte=False,
                vix=vix,
                vix1d=vix1d,
                reason_codes=["missing_volatility_context"],
            )

        spread = round(vix1d - vix, 4)

        if vix1d >= 35.0 or spread >= 8.0:
            reason_codes.append("instability_mode")
            return PremiumContext(
                premium_state="instability",
                allow_0dte=False,
                vix=vix,
                vix1d=vix1d,
                vix1d_minus_vix=spread,
                reason_codes=reason_codes,
            )

        if spread >= 2.0:
            reason_codes.extend(["vix1d_above_vix", "intraday_premium_elevated"])
            return PremiumContext(
                premium_state="elevated_intraday",
                allow_0dte=True,
                vix=vix,
                vix1d=vix1d,
                vix1d_minus_vix=spread,
                reason_codes=reason_codes,
            )

        if spread >= 0.5:
            reason_codes.append("intraday_premium_normal")
            return PremiumContext(
                premium_state="normal",
                allow_0dte=True,
                vix=vix,
                vix1d=vix1d,
                vix1d_minus_vix=spread,
                reason_codes=reason_codes,
            )

        reason_codes.append("premium_compressed")
        return PremiumContext(
            premium_state="compressed",
            allow_0dte=False,
            vix=vix,
            vix1d=vix1d,
            vix1d_minus_vix=spread,
            reason_codes=reason_codes,
        )


zero_dte_premium_context_engine = ZeroDTEPremiumContextEngine()
