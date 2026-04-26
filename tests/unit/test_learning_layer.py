from __future__ import annotations

import json
from pathlib import Path

from learning.ai_reviewer import build_review_prompt
from learning.analyzer import (
    analyze_rejections,
    detect_forward_return_column,
    detect_reason_column,
)
from learning.auto_promotion import (
    ShadowPromotionEvent,
    apply_paper_promotion_if_allowed,
    build_promotion_review,
)
from learning.learning_runner import (
    already_ran_today,
    build_report,
    build_review_output_paths,
    save_review_artifacts,
    save_run_state,
)
from learning.recommender import build_recommendations


def test_analyzer_prefers_existing_reason_and_forward_columns():
    rows = [
        {
            "reject_reason": "momentum_filter",
            "fwd_15m_return": "0.04",
            "fwd_30m_return": "0.02",
        }
    ]

    assert detect_reason_column(rows) == "reject_reason"
    assert detect_forward_return_column(rows) == "fwd_15m_return"


def test_analyzer_groups_by_rejection_reason():
    analysis = analyze_rejections(
        [
            {"reason": "momentum_filter", "fwd_15m_return": "0.10"},
            {"reason": "momentum_filter", "fwd_15m_return": "-0.05"},
            {"reason": "spread_filter", "fwd_15m_return": "0.02"},
        ]
    )

    assert analysis["total_rejected_trades"] == 3
    assert analysis["forward_return_column"] == "fwd_15m_return"
    assert analysis["by_rejection_reason"][0]["rejection_reason"] == "momentum_filter"
    assert analysis["by_rejection_reason"][0]["trade_count"] == 2
    assert analysis["by_rejection_reason"][0]["top_symbols"] == []


def test_recommender_returns_condition_based_schema():
    recommendations = build_recommendations(
        {
            "by_rejection_reason": [
                {
                    "rejection_reason": "momentum_filter",
                    "win_rate": 0.61,
                    "avg_forward_return": 0.03,
                    "trade_count": 25,
                    "top_symbols": [{"symbol": "META", "count": 8}],
                },
                {
                    "rejection_reason": "spread_filter",
                    "win_rate": 0.42,
                    "avg_forward_return": -0.01,
                    "trade_count": 40,
                    "top_symbols": [{"symbol": "MSFT", "count": 4}],
                },
            ]
        }
    )

    assert recommendations[0]["rule_being_tested"] == "momentum_filter"
    assert recommendations[0]["action_type"] == "TEST"
    assert recommendations[0]["sample_size"] == 25
    assert recommendations[0]["confidence_level"] == "medium"
    assert "META" in recommendations[0]["exact_condition"]
    assert recommendations[1]["action_type"] == "KEEP"


def test_runner_report_and_json_output(tmp_path: Path):
    analysis = {
        "reason_column": "reject_reason",
        "forward_return_column": "fwd_15m_return",
        "ticker_column": "symbol",
        "total_rejected_trades": 42,
        "by_rejection_reason": [
            {
                "rejection_reason": "momentum_filter",
                "win_rate": 0.61,
                "avg_forward_return": 0.03,
                "trade_count": 25,
                "top_symbols": [{"symbol": "META", "count": 8}],
            }
        ],
    }
    recommendations = [
        {
            "rule_being_tested": "momentum_filter",
            "exact_condition": "Paper-only shadow test on META only.",
            "why": "Observed win rate 0.61 with positive forward return.",
            "sample_size": 25,
            "confidence_level": "medium",
            "action_type": "TEST",
            "observed_win_rate": 0.61,
            "observed_avg_forward_return": 0.03,
            "observed_top_symbols": [{"symbol": "META", "count": 8}],
        }
    ]
    report = build_report(
        analysis=analysis,
        recommendations=recommendations,
        source_path=Path("logs/near_miss_rejections.csv"),
        ai_review={
            "summary": "Momentum filter may be worth a paper-only shadow test.",
            "recommendations": [
                {
                    "rule_being_tested": "momentum_filter",
                    "exact_condition": "Only test on META.",
                    "why": "Sample is promising but still narrow.",
                    "sample_size": 25,
                    "confidence_level": "medium",
                    "action_type": "TEST",
                }
            ],
        },
        phase="eod",
    )

    paths = build_review_output_paths(run_date_et="2026-03-28", phase="eod")
    for key in ("latest_json", "latest_csv", "dated_json", "dated_csv", "state"):
        paths[key] = tmp_path / paths[key].name

    save_review_artifacts(
        analysis=analysis,
        recommendations=recommendations,
        source_path=Path("logs/near_miss_rejections.csv"),
        ai_review={"summary": "AI review complete", "recommendations": []},
        phase="eod",
        run_date_et="2026-03-28",
        review_dir=tmp_path,
        latest_json_path=paths["latest_json"],
        latest_csv_path=paths["latest_csv"],
    )

    payload = json.loads(paths["latest_json"].read_text(encoding="utf-8"))
    csv_text = paths["latest_csv"].read_text(encoding="utf-8")
    assert "Daily Learning Report" in report
    assert "AI Review:" in report
    assert "Human review required before any change." in report
    assert "TEST momentum_filter" in report
    assert "Condition: Paper-only shadow test on META only." in report
    assert payload["forward_return_column"] == "fwd_15m_return"
    assert payload["phase"] == "eod"
    assert payload["human_review_required"] is True
    assert payload["recommendations"][0]["action_type"] == "TEST"
    assert paths["dated_json"].exists()
    assert paths["dated_csv"].exists()
    assert (
        "rule_being_tested,exact_condition,why,sample_size,confidence_level,action_type" in csv_text
    )
    assert "momentum_filter,Paper-only shadow test on META only." in csv_text


def test_ai_review_prompt_includes_condition_based_schema():
    prompt = build_review_prompt(
        analysis={
            "forward_return_column": "fwd_15m_return",
            "total_rejected_trades": 42,
            "by_rejection_reason": [
                {
                    "rejection_reason": "momentum_filter",
                    "win_rate": 0.61,
                    "avg_forward_return": 0.03,
                    "trade_count": 25,
                    "top_symbols": [{"symbol": "META", "count": 8}],
                }
            ],
        },
        recommendations=[
            {
                "rule_being_tested": "momentum_filter",
                "exact_condition": "Paper-only test on META only.",
                "why": "Observed positive follow-through in the current sample.",
                "sample_size": 25,
                "confidence_level": "medium",
                "action_type": "TEST",
            }
        ],
    )

    assert "momentum_filter" in prompt
    assert "META" in prompt
    assert "exact_condition" in prompt
    assert "action_type" in prompt
    assert "Human review" in prompt or "Human review is always required" in prompt


def test_daily_guard_uses_et_date(tmp_path: Path):
    state_path = tmp_path / "learning_review_state.json"
    save_run_state(
        phase="pre_market",
        source_path=Path("logs/near_miss_rejections.csv"),
        ai_review_used=True,
        path=state_path,
    )
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert already_ran_today(state=state, run_date_et=state["run_date_et"]) is True


def test_auto_promotion_keeps_shadow_when_sample_is_small():
    review = build_promotion_review(
        events=[
            ShadowPromotionEvent(
                trade_date="2026-04-20",
                symbol="AMD",
                side="CALL",
                lane="early_sector_momentum",
                option_return_30m=0.10,
                underlying_return_30m=0.01,
                source_file="unit.csv",
            )
        ]
    )

    assert review["status"] == "keep_shadow"
    assert review["deterministic_pass"] is False
    assert review["paper_config_patch"] == {}


def test_auto_promotion_proposes_paper_patch_with_strong_shadow_sample():
    events = [
        ShadowPromotionEvent(
            trade_date=f"2026-04-{20 + (idx % 5):02d}",
            symbol="AMD" if idx % 2 else "INTC",
            side="CALL",
            lane="early_sector_momentum",
            option_return_30m=0.04 if idx < 14 else -0.01,
            underlying_return_30m=0.005,
            source_file="unit.csv",
        )
        for idx in range(15)
    ]

    review = build_promotion_review(events=events)

    assert review["status"] == "promote_to_paper_proposed"
    assert review["deterministic_pass"] is True
    assert review["paper_config_patch"]["early_sector_momentum"]["shadow_mode"] is False
    assert review["paper_config_patch"]["early_sector_momentum"]["paper_only"] is True


def test_auto_promotion_apply_updates_settings_yaml_when_allowed(tmp_path: Path):
    config_path = tmp_path / "settings.yaml"
    config_path.write_text(
        "profiles:\n  - paper\n\noverrides:\n  options:\n    premium_decay_stop_pct: 0.20\n",
        encoding="utf-8",
    )
    review = {
        "auto_apply_allowed_now": True,
        "paper_config_patch": {
            "early_sector_momentum": {
                "enabled": True,
                "shadow_mode": False,
                "paper_only": True,
            }
        },
    }

    applied = apply_paper_promotion_if_allowed(review, config_path=config_path)
    text = config_path.read_text(encoding="utf-8")

    assert applied == config_path
    assert "early_sector_momentum:" in text
    assert "shadow_mode: false" in text
