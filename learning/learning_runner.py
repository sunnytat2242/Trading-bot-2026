from __future__ import annotations

import argparse
import asyncio
import csv
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.settings import settings  # noqa: E402
from core.clock import market_clock  # noqa: E402
from data.execution import execution_broker  # noqa: E402
from engine.early_momentum import DEFAULT_SHADOW_EVENT_PATH, enrich_shadow_event_csv  # noqa: E402
from learning.ai_reviewer import ai_learning_reviewer  # noqa: E402
from learning.analyzer import analyze_rejections, load_rejected_rows  # noqa: E402
from learning.auto_promotion import (  # noqa: E402
    apply_paper_promotion_if_allowed,
    build_promotion_review,
    render_promotion_review,
    save_promotion_review,
)
from learning.recommender import build_recommendations  # noqa: E402
from monitoring.telegram_alerts import telegram_alerter  # noqa: E402

logger = logging.getLogger(__name__)

DEFAULT_INPUT_PATHS = (
    PROJECT_ROOT / "logs" / "rejected_candidates_learning.csv",
    PROJECT_ROOT / "logs" / "near_miss_rejections.csv",
)
REVIEW_DIR = PROJECT_ROOT / "data" / "learning_reviews"
LATEST_JSON_PATH = REVIEW_DIR / "latest.json"
LATEST_CSV_PATH = REVIEW_DIR / "latest.csv"
STATE_PATH = REVIEW_DIR / "state.json"


def configure_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def resolve_input_path() -> Path | None:
    for path in DEFAULT_INPUT_PATHS:
        if path.exists():
            return path
    return None


def build_review_file_stem(*, run_date_et: str, phase: str) -> str:
    return f"{run_date_et}_{phase}"


def build_review_output_paths(
    *,
    run_date_et: str,
    phase: str,
    review_dir: Path = REVIEW_DIR,
    latest_json_path: Path = LATEST_JSON_PATH,
    latest_csv_path: Path = LATEST_CSV_PATH,
    state_path: Path = STATE_PATH,
) -> dict[str, Path]:
    stem = build_review_file_stem(run_date_et=run_date_et, phase=phase)
    return {
        "review_dir": review_dir,
        "latest_json": latest_json_path,
        "latest_csv": latest_csv_path,
        "dated_json": review_dir / f"{stem}.json",
        "dated_csv": review_dir / f"{stem}.csv",
        "state": state_path,
    }


def build_report(
    *,
    analysis: dict[str, Any],
    recommendations: list[dict[str, Any]],
    source_path: Path,
    ai_review: dict[str, Any] | None = None,
    promotion_review: dict[str, Any] | None = None,
    phase: str = "manual",
) -> str:
    lines = [
        "Daily Learning Report",
        "",
        f"Source: {source_path.name}",
        f"Run phase: {phase}",
        f"Forward return used: {analysis.get('forward_return_column', 'n/a')}",
        f"Total rejected trades: {analysis.get('total_rejected_trades', 0)}",
        "",
        "Top Issues:",
    ]

    for row in analysis.get("by_rejection_reason", [])[:3]:
        lines.append(
            "- "
            f"{row['rejection_reason']}: "
            f"win rate {row['win_rate']:.2f}, "
            f"avg forward return {row['avg_forward_return']:.2%}, "
            f"count {row['trade_count']}"
        )

    lines.extend(["", "Recommendations:"])
    if not recommendations:
        lines.append("1. Keep current filters unchanged")
    else:
        for idx, recommendation in enumerate(recommendations, start=1):
            action_text = (
                f"{recommendation['action_type']} {recommendation['rule_being_tested']} "
                f"(confidence {recommendation['confidence_level']}, "
                f"n={recommendation['sample_size']})"
            )
            lines.append(f"{idx}. {action_text}")
            lines.append(f"   Condition: {recommendation['exact_condition']}")

    if ai_review:
        lines.extend(["", "AI Review:"])
        summary = str(ai_review.get("summary") or "").strip()
        if summary:
            lines.append(summary)
        ai_recommendations = ai_review.get("recommendations", []) or []
        for item in ai_recommendations[:3]:
            lines.append(
                "- "
                f"{item.get('action_type', 'KEEP')} {item.get('rule_being_tested', 'unknown')} "
                f"(confidence {item.get('confidence_level', 'low')}, "
                f"n={item.get('sample_size', 'n/a')})"
            )
            if item.get("exact_condition"):
                lines.append(f"  Condition: {item.get('exact_condition')}")
        lines.append("Human review required before any change.")
    if promotion_review:
        lines.append(render_promotion_review(promotion_review))
    return "\n".join(lines)


def load_run_state(path: Path = STATE_PATH) -> dict[str, Any]:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return {}


def already_ran_today(*, state: dict[str, Any], run_date_et: str) -> bool:
    return str(state.get("run_date_et") or "") == run_date_et


def save_run_state(
    *,
    phase: str,
    source_path: Path,
    ai_review_used: bool,
    path: Path = STATE_PATH,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "run_date_et": market_clock.now_et().date().isoformat(),
        "phase": phase,
        "source_file": str(source_path),
        "ai_review_used": ai_review_used,
        "updated_at": datetime.now(UTC).isoformat(),
    }
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def save_recommendations(
    *,
    analysis: dict[str, Any],
    recommendations: list[dict[str, Any]],
    source_path: Path,
    ai_review: dict[str, Any] | None = None,
    promotion_review: dict[str, Any] | None = None,
    phase: str = "manual",
    run_date_et: str,
) -> dict[str, Any]:
    return {
        "generated_at": datetime.now(UTC).isoformat(),
        "run_date_et": run_date_et,
        "source_file": str(source_path),
        "reason_column": analysis.get("reason_column"),
        "forward_return_column": analysis.get("forward_return_column"),
        "ticker_column": analysis.get("ticker_column"),
        "total_rejected_trades": analysis.get("total_rejected_trades", 0),
        "phase": phase,
        "recommendations": recommendations,
        "ai_review": ai_review,
        "promotion_review": promotion_review,
        "human_review_required": True,
    }


def _build_recommendation_csv_rows(payload: dict[str, Any]) -> list[dict[str, Any]]:
    recommendations = payload.get("recommendations", []) or []
    ai_review = payload.get("ai_review") or {}
    ai_summary = ai_review.get("summary")
    ai_recommendations = {
        str(item.get("rule_being_tested") or ""): item
        for item in (ai_review.get("recommendations", []) or [])
        if str(item.get("rule_being_tested") or "")
    }

    rows: list[dict[str, Any]] = []
    seen_reasons: set[str] = set()
    for recommendation in recommendations:
        reason = str(recommendation.get("rule_being_tested") or "")
        seen_reasons.add(reason)
        ai_item = ai_recommendations.get(reason, {})
        rows.append(
            {
                "generated_at": payload.get("generated_at"),
                "run_date_et": payload.get("run_date_et"),
                "phase": payload.get("phase"),
                "source_file": payload.get("source_file"),
                "reason_column": payload.get("reason_column"),
                "forward_return_column": payload.get("forward_return_column"),
                "ticker_column": payload.get("ticker_column"),
                "total_rejected_trades": payload.get("total_rejected_trades"),
                "rule_being_tested": reason,
                "exact_condition": recommendation.get("exact_condition"),
                "why": recommendation.get("why"),
                "sample_size": recommendation.get("sample_size"),
                "confidence_level": recommendation.get("confidence_level"),
                "action_type": recommendation.get("action_type"),
                "observed_win_rate": recommendation.get("observed_win_rate"),
                "observed_avg_forward_return": recommendation.get("observed_avg_forward_return"),
                "observed_top_symbols": json.dumps(
                    recommendation.get("observed_top_symbols") or [],
                    separators=(",", ":"),
                ),
                "ai_summary": ai_summary,
                "ai_rule_being_tested": ai_item.get("rule_being_tested"),
                "ai_exact_condition": ai_item.get("exact_condition"),
                "ai_why": ai_item.get("why"),
                "ai_sample_size": ai_item.get("sample_size"),
                "ai_confidence_level": ai_item.get("confidence_level"),
                "ai_action_type": ai_item.get("action_type"),
                "human_review_required": True,
            }
        )

    for reason, ai_item in ai_recommendations.items():
        if reason in seen_reasons:
            continue
        rows.append(
            {
                "generated_at": payload.get("generated_at"),
                "run_date_et": payload.get("run_date_et"),
                "phase": payload.get("phase"),
                "source_file": payload.get("source_file"),
                "reason_column": payload.get("reason_column"),
                "forward_return_column": payload.get("forward_return_column"),
                "ticker_column": payload.get("ticker_column"),
                "total_rejected_trades": payload.get("total_rejected_trades"),
                "rule_being_tested": reason,
                "exact_condition": "",
                "why": "",
                "sample_size": "",
                "confidence_level": "",
                "action_type": "",
                "observed_win_rate": "",
                "observed_avg_forward_return": "",
                "observed_top_symbols": "",
                "ai_summary": ai_summary,
                "ai_rule_being_tested": ai_item.get("rule_being_tested"),
                "ai_exact_condition": ai_item.get("exact_condition"),
                "ai_why": ai_item.get("why"),
                "ai_sample_size": ai_item.get("sample_size"),
                "ai_confidence_level": ai_item.get("confidence_level"),
                "ai_action_type": ai_item.get("action_type"),
                "human_review_required": True,
            }
        )
    return rows


def save_review_artifacts(
    *,
    analysis: dict[str, Any],
    recommendations: list[dict[str, Any]],
    source_path: Path,
    ai_review: dict[str, Any] | None = None,
    promotion_review: dict[str, Any] | None = None,
    phase: str = "manual",
    run_date_et: str,
    review_dir: Path = REVIEW_DIR,
    latest_json_path: Path = LATEST_JSON_PATH,
    latest_csv_path: Path = LATEST_CSV_PATH,
    state_path: Path = STATE_PATH,
) -> dict[str, Path]:
    paths = build_review_output_paths(
        run_date_et=run_date_et,
        phase=phase,
        review_dir=review_dir,
        latest_json_path=latest_json_path,
        latest_csv_path=latest_csv_path,
        state_path=state_path,
    )
    paths["review_dir"].mkdir(parents=True, exist_ok=True)

    payload = save_recommendations(
        analysis=analysis,
        recommendations=recommendations,
        source_path=source_path,
        ai_review=ai_review,
        promotion_review=promotion_review,
        phase=phase,
        run_date_et=run_date_et,
    )
    csv_rows = _build_recommendation_csv_rows(payload)

    for json_path in (paths["latest_json"], paths["dated_json"]):
        json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    fieldnames = (
        list(csv_rows[0].keys())
        if csv_rows
        else [
            "generated_at",
            "run_date_et",
            "phase",
            "source_file",
            "reason_column",
            "forward_return_column",
            "ticker_column",
            "total_rejected_trades",
            "rule_being_tested",
            "exact_condition",
            "why",
            "sample_size",
            "confidence_level",
            "action_type",
            "observed_win_rate",
            "observed_avg_forward_return",
            "observed_top_symbols",
            "ai_summary",
            "ai_rule_being_tested",
            "ai_exact_condition",
            "ai_why",
            "ai_sample_size",
            "ai_confidence_level",
            "ai_action_type",
            "human_review_required",
        ]
    )
    for csv_path in (paths["latest_csv"], paths["dated_csv"]):
        with csv_path.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(csv_rows)

    return paths


async def maybe_send_telegram_report(report: str) -> bool:
    if not settings.telegram.enabled:
        logger.info("Telegram disabled; skipping learning report send")
        return False
    started = await telegram_alerter.start()
    if not started:
        logger.warning("Telegram alerter unavailable; skipping learning report send")
        return False
    try:
        return await telegram_alerter.send_message(report, "daily_learning_report")
    finally:
        await telegram_alerter.stop()


async def run(
    *,
    phase: str = "manual",
    force: bool = False,
    use_ai: bool = True,
) -> int:
    run_date_et = market_clock.now_et().date().isoformat()
    if not force and already_ran_today(state=load_run_state(), run_date_et=run_date_et):
        logger.info("Learning review already ran today (%s ET); skipping", run_date_et)
        return 0

    input_path = resolve_input_path()
    if input_path is None:
        logger.warning("No rejected-trade learning file found under logs/")
        return 0

    try:
        rows = load_rejected_rows(input_path)
    except FileNotFoundError:
        logger.warning("Learning input file missing: %s", input_path)
        return 0
    except Exception as exc:
        logger.warning("Failed to load learning input %s: %s", input_path, exc)
        return 0

    if not rows:
        logger.warning("Learning input file is empty: %s", input_path)
        return 0

    try:
        analysis = analyze_rejections(rows)
    except ValueError as exc:
        logger.warning("%s", exc)
        return 0
    except Exception as exc:
        logger.warning("Failed to analyze rejected trades: %s", exc)
        return 0

    recommendations = build_recommendations(analysis)
    ai_review = None
    if use_ai:
        try:
            ai_review = await ai_learning_reviewer.review(
                analysis=analysis,
                recommendations=recommendations,
            )
        except Exception as exc:
            logger.warning("Failed to run AI learning review: %s", exc)
    promotion_review = None
    if settings.auto_learning.enabled and settings.auto_learning.promotion_evaluator_enabled:
        try:
            if DEFAULT_SHADOW_EVENT_PATH.exists():
                await enrich_shadow_event_csv(
                    input_path=DEFAULT_SHADOW_EVENT_PATH,
                    fetch_bars=execution_broker.get_bars,
                )
            promotion_review = build_promotion_review(ai_review=ai_review)
            applied_path = apply_paper_promotion_if_allowed(promotion_review)
            if applied_path is not None:
                promotion_review["auto_applied_config_path"] = str(applied_path)
            save_promotion_review(promotion_review)
        except Exception as exc:
            logger.warning("Failed to run auto-promotion evaluator: %s", exc)
    report = build_report(
        analysis=analysis,
        recommendations=recommendations,
        source_path=input_path,
        ai_review=ai_review,
        promotion_review=promotion_review,
        phase=phase,
    )
    saved_paths: dict[str, Path] | None = None
    try:
        saved_paths = save_review_artifacts(
            analysis=analysis,
            recommendations=recommendations,
            source_path=input_path,
            ai_review=ai_review,
            promotion_review=promotion_review,
            phase=phase,
            run_date_et=run_date_et,
        )
    except Exception as exc:
        logger.warning("Failed to save learning recommendations: %s", exc)
        return 0
    print(report)
    try:
        await maybe_send_telegram_report(report)
    except Exception as exc:
        logger.warning("Failed to send learning report to Telegram: %s", exc)
    try:
        save_run_state(
            phase=phase,
            source_path=input_path,
            ai_review_used=ai_review is not None,
        )
    except Exception as exc:
        logger.warning("Failed to save learning run state: %s", exc)
    if saved_paths is not None:
        logger.info(
            "Saved learning review artifacts to %s (latest JSON: %s, latest CSV: %s)",
            saved_paths["review_dir"],
            saved_paths["latest_json"],
            saved_paths["latest_csv"],
        )
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Run daily learning review")
    parser.add_argument(
        "--phase",
        choices=("pre_market", "eod", "manual"),
        default="manual",
        help="Run context label used for the once-per-day guard",
    )
    parser.add_argument("--force", action="store_true", help="Run even if already completed today")
    parser.add_argument(
        "--no-ai", action="store_true", help="Skip AI review and use deterministic stats only"
    )
    args = parser.parse_args()
    configure_logging()
    try:
        raise SystemExit(
            asyncio.run(run(phase=args.phase, force=args.force, use_ai=not args.no_ai))
        )
    except KeyboardInterrupt:
        logger.warning("Learning runner interrupted")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
