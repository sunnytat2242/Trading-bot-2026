from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from strategy.ai_verdict import (
    AIVerdict,
    AIVerdictResult,
    _format_options_semantics,
    _format_trade_expression,
    _parse_verdict_json,
    is_ai_trade_approved,
    is_approving_recommendation,
)


def test_format_trade_expression_includes_bearish_long_put_context():
    text = _format_trade_expression(
        {
            "trade_mode": "options",
            "options_mode": "aggressive",
            "thesis_direction": "short",
            "position_side": "long",
            "option_type": "put",
            "setup": "stage4",
            "rationale": "bearish long premium put swing",
        }
    )

    assert "Trade Mode: options" in text
    assert "Underlying Thesis: short" in text
    assert "Position Side: long" in text
    assert "Option Type: put" in text
    assert "Strategy Intent: bearish long premium put swing" in text


def test_format_options_semantics_makes_long_put_bearish_unambiguous():
    text = _format_options_semantics(
        {
            "trade_mode": "options",
            "options_mode": "aggressive",
            "thesis_direction": "short",
            "position_side": "long",
            "option_type": "put",
            "setup": "stage4",
            "rationale": "bearish long premium put swing",
        }
    )

    assert "BUY PUT = bearish long-premium expression." in text
    assert "Actual Trade: BUY PUT" in text
    assert "Directional Meaning: bearish exposure via owned put premium." in text
    assert "Semantic Check: bearish thesis + BUY PUT is coherent." in text


@pytest.mark.asyncio
async def test_ai_verdict_prompt_includes_trade_expression_for_puts():
    verdict = AIVerdict()
    captured: dict[str, object] = {}

    def fake_call_claude(model: str, max_tokens: int, user_prompt: str):
        captured["model"] = model
        captured["max_tokens"] = max_tokens
        captured["user_prompt"] = user_prompt
        return SimpleNamespace(
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
            content=[
                SimpleNamespace(
                    text='{"conviction": 62, "recommendation": "buy", "reasoning": "ok", "key_risk": "theta"}'
                )
            ],
        )

    with (
        patch("strategy.ai_verdict.check_daily_budget", AsyncMock(return_value=(True, 0.0, 10.0))),
        patch("strategy.ai_verdict.log_api_usage", AsyncMock()),
        patch.object(verdict, "_call_claude", side_effect=fake_call_claude),
    ):
        result = await verdict.evaluate(
            ticker="MSFT",
            price=390.0,
            technicals={"rsi_14": 41.0},
            fundamentals={},
            news_headlines=[],
            sentiment_score=-0.2,
            analyst_consensus={},
            earnings_calendar=[],
            regime="HIGH_VOL",
            signal_gate_checks=["minervini_stage4", "confirming_indicators (3)"],
            trade_context={
                "trade_mode": "options",
                "options_mode": "aggressive",
                "thesis_direction": "short",
                "position_side": "long",
                "option_type": "put",
                "setup": "stage4",
                "rationale": "bearish long premium put swing",
            },
        )

    assert result.conviction == 62
    prompt = str(captured["user_prompt"])
    assert "=== TRADE EXPRESSION ===" in prompt
    assert "=== OPTIONS SEMANTICS ===" in prompt
    assert "Underlying Thesis: short" in prompt
    assert "Position Side: long" in prompt
    assert "Option Type: put" in prompt
    assert "Strategy Intent: bearish long premium put swing" in prompt
    assert "BUY PUT = bearish long-premium expression." in prompt
    assert "Actual Trade: BUY PUT" in prompt
    assert "For BUY PUT, 'approve' means approve buying the put" in prompt


@pytest.mark.asyncio
async def test_ai_verdict_retries_when_model_misreads_bearish_long_put():
    verdict = AIVerdict()
    calls: list[str] = []

    def fake_call_claude(model: str, max_tokens: int, user_prompt: str):
        calls.append(user_prompt)
        if len(calls) == 1:
            payload = (
                '{"conviction": 28, "recommendation": "avoid", '
                '"reasoning": "This trade is contradictory because a bearish thesis paired '
                'with a long put position is actually bullish.", '
                '"key_risk": "semantics"}'
            )
        else:
            payload = (
                '{"conviction": 68, "recommendation": "buy", '
                '"reasoning": "The bearish long put expression is coherent and the setup is valid.", '
                '"key_risk": "theta"}'
            )
        return SimpleNamespace(
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
            content=[SimpleNamespace(text=payload)],
        )

    with (
        patch("strategy.ai_verdict.check_daily_budget", AsyncMock(return_value=(True, 0.0, 10.0))),
        patch("strategy.ai_verdict.log_api_usage", AsyncMock()),
        patch.object(verdict, "_call_claude", side_effect=fake_call_claude),
    ):
        result = await verdict.evaluate(
            ticker="MSFT",
            price=390.0,
            technicals={"rsi_14": 41.0},
            fundamentals={},
            news_headlines=[],
            sentiment_score=-0.2,
            analyst_consensus={},
            earnings_calendar=[],
            regime="HIGH_VOL",
            signal_gate_checks=["minervini_stage4", "confirming_indicators (3)"],
            trade_context={
                "trade_mode": "options",
                "options_mode": "aggressive",
                "thesis_direction": "short",
                "position_side": "long",
                "option_type": "put",
                "setup": "stage4",
                "rationale": "bearish long premium put swing",
            },
        )

    assert len(calls) == 2
    assert "IMPORTANT CORRECTION:" in calls[1]
    assert result.conviction == 68
    assert result.recommendation == "buy"
    assert result.input_tokens == 20
    assert result.output_tokens == 10


@pytest.mark.asyncio
async def test_ai_verdict_retries_when_model_says_long_premium_put_is_contradictory():
    verdict = AIVerdict()
    calls: list[str] = []

    def fake_call_claude(model: str, max_tokens: int, user_prompt: str):
        calls.append(user_prompt)
        if len(calls) == 1:
            payload = (
                '{"conviction": 28, "recommendation": "avoid", '
                '"reasoning": "Signal exhibits severe semantic contradiction: bearish thesis paired '
                'with long premium put is actually bullish.", '
                '"key_risk": "semantics"}'
            )
        else:
            payload = (
                '{"conviction": 66, "recommendation": "buy", '
                '"reasoning": "The bearish long premium put expression is coherent.", '
                '"key_risk": "theta"}'
            )
        return SimpleNamespace(
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
            content=[SimpleNamespace(text=payload)],
        )

    with (
        patch("strategy.ai_verdict.check_daily_budget", AsyncMock(return_value=(True, 0.0, 10.0))),
        patch("strategy.ai_verdict.log_api_usage", AsyncMock()),
        patch.object(verdict, "_call_claude", side_effect=fake_call_claude),
    ):
        result = await verdict.evaluate(
            ticker="DVLT",
            price=3.0,
            technicals={"rsi_14": 35.0},
            fundamentals={},
            news_headlines=[],
            sentiment_score=-0.3,
            analyst_consensus={},
            earnings_calendar=[],
            regime="HIGH_VOL",
            signal_gate_checks=["minervini_stage4", "confirming_indicators (3)"],
            trade_context={
                "trade_mode": "options",
                "options_mode": "aggressive",
                "thesis_direction": "short",
                "position_side": "long",
                "option_type": "put",
                "setup": "stage4",
                "rationale": "bearish long premium put swing",
            },
        )

    assert len(calls) == 2
    assert result.conviction == 66


@pytest.mark.asyncio
async def test_ai_verdict_does_not_retry_when_long_put_is_described_correctly():
    verdict = AIVerdict()
    calls: list[str] = []

    def fake_call_claude(model: str, max_tokens: int, user_prompt: str):
        calls.append(user_prompt)
        payload = (
            '{"conviction": 45, "recommendation": "neutral", '
            '"reasoning": "A bearish thesis paired with a long put is coherent and not contradictory, '
            'but analyst conflict keeps conviction below threshold.", '
            '"key_risk": "analyst_mismatch"}'
        )
        return SimpleNamespace(
            usage=SimpleNamespace(input_tokens=10, output_tokens=5),
            content=[SimpleNamespace(text=payload)],
        )

    with (
        patch("strategy.ai_verdict.check_daily_budget", AsyncMock(return_value=(True, 0.0, 10.0))),
        patch("strategy.ai_verdict.log_api_usage", AsyncMock()),
        patch.object(verdict, "_call_claude", side_effect=fake_call_claude),
    ):
        result = await verdict.evaluate(
            ticker="MSFT",
            price=390.0,
            technicals={"rsi_14": 41.0},
            fundamentals={},
            news_headlines=[],
            sentiment_score=-0.2,
            analyst_consensus={},
            earnings_calendar=[],
            regime="HIGH_VOL",
            signal_gate_checks=["minervini_stage4", "confirming_indicators (3)"],
            trade_context={
                "trade_mode": "options",
                "options_mode": "aggressive",
                "thesis_direction": "short",
                "position_side": "long",
                "option_type": "put",
                "setup": "stage4",
                "rationale": "bearish long premium put swing",
            },
        )

    assert len(calls) == 1
    assert result.conviction == 45


def test_is_approving_recommendation_only_accepts_buy_labels():
    assert is_approving_recommendation("buy") is True
    assert is_approving_recommendation("strong_buy") is True
    assert is_approving_recommendation("neutral") is False
    assert is_approving_recommendation("avoid") is False


def test_is_ai_trade_approved_requires_conviction_and_buy_label():
    assert (
        is_ai_trade_approved(
            SimpleNamespace(conviction=72, recommendation="buy"),
            35,
        )
        is True
    )
    assert (
        is_ai_trade_approved(
            SimpleNamespace(conviction=72, recommendation="strong_buy"),
            35,
        )
        is True
    )
    assert (
        is_ai_trade_approved(
            SimpleNamespace(conviction=72, recommendation="avoid"),
            35,
        )
        is False
    )


def test_parse_verdict_json_marks_conviction_only_fallback():
    parsed = _parse_verdict_json("conviction: 72")

    assert parsed["conviction"] == 72
    assert parsed["parse_fallback"] == "conviction_only"


def test_is_ai_trade_approved_allows_conviction_only_fallback_above_threshold():
    assert (
        is_ai_trade_approved(
            AIVerdictResult(
                conviction=72,
                recommendation="neutral",
                parse_fallback="conviction_only",
            ),
            35,
        )
        is True
    )
    assert (
        is_ai_trade_approved(
            AIVerdictResult(
                conviction=34,
                recommendation="neutral",
                parse_fallback="conviction_only",
            ),
            35,
        )
        is False
    )
    assert (
        is_ai_trade_approved(
            SimpleNamespace(conviction=34, recommendation="buy"),
            35,
        )
        is False
    )
