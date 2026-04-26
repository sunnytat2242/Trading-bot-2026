from __future__ import annotations

import csv
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean, median
from typing import Any

import yaml

from config.settings import settings
from core.clock import market_clock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_SHADOW_SOURCES = (
    PROJECT_ROOT / "logs" / "early_sector_shadow.csv",
    PROJECT_ROOT
    / "data"
    / "analysis"
    / "high_momentum_validation_playback_20260425_after_impl.csv",
    PROJECT_ROOT / "data" / "analysis" / "high_momentum_validation_playback_20260425.csv",
)


@dataclass(frozen=True)
class ShadowPromotionEvent:
    trade_date: str
    symbol: str
    side: str
    lane: str
    option_return_30m: float | None
    underlying_return_30m: float | None
    source_file: str


def _to_float(value: object) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _first_present(row: dict[str, Any], names: tuple[str, ...]) -> object:
    for name in names:
        if name in row and str(row.get(name) or "").strip():
            return row.get(name)
    return None


def load_shadow_promotion_events(
    sources: tuple[Path, ...] = DEFAULT_SHADOW_SOURCES,
) -> list[ShadowPromotionEvent]:
    seen: set[tuple[str, str, str]] = set()
    events: list[ShadowPromotionEvent] = []
    for source in sources:
        if not source.exists():
            continue
        with source.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            for row in reader:
                trade_date = str(
                    _first_present(row, ("trade_date", "date", "run_date_et")) or ""
                ).strip()
                symbol = str(_first_present(row, ("symbol", "ticker")) or "").strip().upper()
                if not trade_date or not symbol:
                    continue
                lane = str(
                    _first_present(row, ("lane", "entry_lane", "hm_mode")) or "unknown"
                ).strip()
                dedup_key = (trade_date[:10], symbol, lane)
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)
                option_return = _to_float(
                    _first_present(
                        row,
                        (
                            "option_return_30m",
                            "sampled_option_30m",
                            "fwd_option_return_30m",
                        ),
                    )
                )
                underlying_return = _to_float(
                    _first_present(
                        row,
                        (
                            "close_return_30m",
                            "fwd_30m_side_return",
                            "sampled_underlying_30m",
                        ),
                    )
                )
                events.append(
                    ShadowPromotionEvent(
                        trade_date=trade_date[:10],
                        symbol=symbol,
                        side=str(_first_present(row, ("side", "option_type")) or "").upper(),
                        lane=lane,
                        option_return_30m=option_return,
                        underlying_return_30m=underlying_return,
                        source_file=str(source.relative_to(PROJECT_ROOT)),
                    )
                )
    return events


def _summarize_events(events: list[ShadowPromotionEvent]) -> dict[str, Any]:
    option_returns = [e.option_return_30m for e in events if e.option_return_30m is not None]
    underlying_returns = [
        e.underlying_return_30m for e in events if e.underlying_return_30m is not None
    ]
    severe_threshold = settings.auto_learning.severe_fakeout_option_return
    return {
        "shadow_events": len(events),
        "shadow_trading_days": len({e.trade_date for e in events}),
        "option_30m_covered": len(option_returns),
        "option_30m_win_rate": (
            sum(1 for value in option_returns if value > 0) / len(option_returns)
            if option_returns
            else None
        ),
        "avg_option_30m_return": mean(option_returns) if option_returns else None,
        "median_option_30m_return": median(option_returns) if option_returns else None,
        "severe_fakeouts": sum(1 for value in option_returns if value <= severe_threshold),
        "underlying_30m_covered": len(underlying_returns),
        "avg_underlying_30m_return": mean(underlying_returns) if underlying_returns else None,
        "symbols": sorted({e.symbol for e in events}),
        "sources": sorted({e.source_file for e in events}),
    }


def _promotion_checks(summary: dict[str, Any]) -> list[dict[str, Any]]:
    cfg = settings.auto_learning
    checks = [
        (
            "min_shadow_trading_days",
            int(summary["shadow_trading_days"]) >= cfg.min_shadow_trading_days,
            summary["shadow_trading_days"],
            cfg.min_shadow_trading_days,
        ),
        (
            "min_shadow_trades",
            int(summary["option_30m_covered"]) >= cfg.min_shadow_trades,
            summary["option_30m_covered"],
            cfg.min_shadow_trades,
        ),
        (
            "min_option_30m_win_rate",
            (summary["option_30m_win_rate"] or 0.0) >= cfg.min_option_30m_win_rate,
            summary["option_30m_win_rate"],
            cfg.min_option_30m_win_rate,
        ),
        (
            "min_avg_option_30m_return",
            (summary["avg_option_30m_return"] or -1.0) > cfg.min_avg_option_30m_return,
            summary["avg_option_30m_return"],
            cfg.min_avg_option_30m_return,
        ),
        (
            "min_median_option_30m_return",
            (summary["median_option_30m_return"] or -1.0) >= cfg.min_median_option_30m_return,
            summary["median_option_30m_return"],
            cfg.min_median_option_30m_return,
        ),
        (
            "max_severe_fakeouts",
            int(summary["severe_fakeouts"]) <= cfg.max_severe_fakeouts,
            summary["severe_fakeouts"],
            cfg.max_severe_fakeouts,
        ),
    ]
    return [
        {"name": name, "passed": passed, "actual": actual, "required": required}
        for name, passed, actual, required in checks
    ]


def build_promotion_review(
    *,
    ai_review: dict[str, Any] | None = None,
    events: list[ShadowPromotionEvent] | None = None,
) -> dict[str, Any]:
    cfg = settings.auto_learning
    events = list(events if events is not None else load_shadow_promotion_events())
    summary = _summarize_events(events)
    checks = _promotion_checks(summary)
    deterministic_pass = bool(checks) and all(bool(item["passed"]) for item in checks)
    paper_config_patch = {
        "early_sector_momentum": {
            "enabled": True,
            "shadow_mode": False,
            "paper_only": True,
            "max_trades_per_day": cfg.paper_max_trades_per_day,
            "max_starter_risk_pct": cfg.paper_max_starter_risk_pct,
            "require_orb": True,
            "require_vwap": True,
        }
    }
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "run_date_et": market_clock.now_et().date().isoformat(),
        "feature": "early_sector_momentum",
        "status": "promote_to_paper_proposed" if deterministic_pass else "keep_shadow",
        "deterministic_pass": deterministic_pass,
        "checks": checks,
        "summary": summary,
        "paper_config_patch": paper_config_patch if deterministic_pass else {},
        "auto_apply_paper_promotions": cfg.auto_apply_paper_promotions,
        "auto_apply_allowed_now": bool(
            deterministic_pass and cfg.auto_apply_paper_promotions and settings.is_paper
        ),
        "live_requires_human_approval": cfg.human_approval_required_for_live,
        "ai_review_context": (
            {
                "summary": ai_review.get("summary"),
                "recommendations": ai_review.get("recommendations", [])[:3],
            }
            if ai_review and cfg.use_ai_review_context
            else None
        ),
    }


def save_promotion_review(review: dict[str, Any]) -> dict[str, Path]:
    output_dir = PROJECT_ROOT / settings.auto_learning.promotion_output_dir
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{review['run_date_et']}_auto_promotion"
    latest_path = output_dir / "auto_promotion_latest.json"
    dated_path = output_dir / f"{stem}.json"
    for path in (latest_path, dated_path):
        path.write_text(json.dumps(review, indent=2), encoding="utf-8")
    return {"latest": latest_path, "dated": dated_path}


def apply_paper_promotion_if_allowed(
    review: dict[str, Any],
    *,
    config_path: Path = PROJECT_ROOT / "config" / "settings.yaml",
) -> Path | None:
    if not bool(review.get("auto_apply_allowed_now")):
        return None
    patch = review.get("paper_config_patch") or {}
    if not isinstance(patch, dict) or not patch:
        return None

    data = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Config file must contain a mapping: {config_path}")
    overrides = data.setdefault("overrides", {})
    if not isinstance(overrides, dict):
        raise ValueError("settings.yaml overrides must be a mapping")

    for section, values in patch.items():
        if not isinstance(values, dict):
            continue
        section_map = overrides.setdefault(str(section), {})
        if not isinstance(section_map, dict):
            raise ValueError(f"settings.yaml overrides.{section} must be a mapping")
        section_map.update(values)

    header = [
        "# ============================================================",
        "# AI Trading Bot — Active Config Manifest",
        "# ============================================================",
        "# The effective runtime config is composed from:",
        "#   1. config/settings.base.yaml",
        "#   2. each named profile listed below",
        "#   3. optional overrides in this file",
        "#",
        "# Environment overrides:",
        "#   TRADING_BOT_PROFILE=paper,alpaca-options",
        "#   TRADING_BOT_EXTRA_PROFILES=test-overrides",
        "# ============================================================",
        "",
    ]
    content = "\n".join(header) + yaml.safe_dump(data, sort_keys=False)
    tmp = config_path.with_suffix(".tmp")
    tmp.write_text(content, encoding="utf-8")
    tmp.replace(config_path)
    return config_path


def render_promotion_review(review: dict[str, Any]) -> str:
    summary = review.get("summary") or {}
    lines = [
        "",
        "Auto Promotion Review:",
        f"- Feature: {review.get('feature')}",
        f"- Status: {review.get('status')}",
        f"- Shadow days: {summary.get('shadow_trading_days', 0)}",
        f"- Option-covered shadow trades: {summary.get('option_30m_covered', 0)}",
        f"- 30m option win rate: {_fmt_pct(summary.get('option_30m_win_rate'))}",
        f"- Avg / median 30m option return: "
        f"{_fmt_pct(summary.get('avg_option_30m_return'))} / "
        f"{_fmt_pct(summary.get('median_option_30m_return'))}",
        f"- Severe fakeouts: {summary.get('severe_fakeouts', 0)}",
        f"- Auto-apply allowed now: {review.get('auto_apply_allowed_now')}",
    ]
    return "\n".join(lines)


def _fmt_pct(value: object) -> str:
    if value is None:
        return "n/a"
    try:
        return f"{float(value):.2%}"
    except (TypeError, ValueError):
        return "n/a"
