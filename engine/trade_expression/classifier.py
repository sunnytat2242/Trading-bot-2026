from __future__ import annotations

from core.models import OptionType, Signal

from .models import SetupState, StateClassification


def classify_setup_state(signal: Signal) -> StateClassification:
    fingerprint = signal.fingerprint or {}
    missing_inputs: list[str] = []

    if "setup_type" not in fingerprint:
        missing_inputs.append("setup_type")
    if "bars_since_event" not in fingerprint:
        missing_inputs.append("bars_since_event")

    if missing_inputs:
        return StateClassification(
            state=SetupState.INVALID,
            confidence=0.0,
            reason_codes=("missing_required_inputs",),
            missing_inputs=tuple(missing_inputs),
        )

    setup_type = str(fingerprint.get("setup_type") or "").strip().lower()
    entry_lane = str(fingerprint.get("entry_lane") or "").strip().lower()
    bars_since_event_raw = fingerprint.get("bars_since_event", -1)
    bars_since_event = -1 if bars_since_event_raw is None else int(bars_since_event_raw)
    intraday_chg = float(fingerprint.get("entry_intraday_chg", 0.0) or 0.0)
    volume_ratio = float(fingerprint.get("entry_volume_ratio", 0.0) or 0.0)
    is_reversal_trade = bool(fingerprint.get("is_reversal_trade", False))

    if is_reversal_trade or "reversal" in setup_type:
        return StateClassification(
            state=SetupState.REVERSAL_RISK,
            confidence=0.9,
            reason_codes=("reversal_trade",),
        )

    if "compression" in setup_type:
        return StateClassification(
            state=SetupState.RANGE_COMPRESSION,
            confidence=0.75,
            reason_codes=("compression_setup",),
        )

    if entry_lane == "gap_extension":
        return StateClassification(
            state=SetupState.EXTENDED_CONTINUATION,
            confidence=0.7,
            reason_codes=("gap_extension",),
        )

    if bars_since_event < 0:
        return StateClassification(
            state=SetupState.INVALID,
            confidence=0.0,
            reason_codes=("bars_since_event_invalid",),
            missing_inputs=("bars_since_event",),
        )

    if setup_type == "impulse" or bars_since_event <= 1:
        return StateClassification(
            state=SetupState.EARLY_BREAKOUT,
            confidence=0.8,
            reason_codes=("fresh_impulse", entry_lane or "entry_lane_unknown"),
        )

    # Align the "late but still tradeable" bucket with the freshness gate's
    # continuation window so live credit-spread candidates can actually
    # survive long enough to reach execution.
    if 2 <= bars_since_event <= 4 and abs(intraday_chg) <= 0.01 and volume_ratio >= 0.75:
        return StateClassification(
            state=SetupState.LATE_STABLE,
            confidence=0.62,
            reason_codes=("late_but_stable",),
        )

    if bars_since_event <= 7:
        return StateClassification(
            state=SetupState.CONFIRMED_CONTINUATION,
            confidence=0.72,
            reason_codes=("confirmed_continuation_window",),
        )

    return StateClassification(
        state=SetupState.EXTENDED_CONTINUATION,
        confidence=0.58,
        reason_codes=("extended_move",),
    )


def resolve_legacy_expression(signal: Signal) -> str:
    if signal.option_type == OptionType.CALL:
        return "long_call"
    if signal.option_type == OptionType.PUT:
        return "long_put"
    return "reject"
