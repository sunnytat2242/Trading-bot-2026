from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from strategy.ai_verdict import AIVerdict, _format_trade_expression


def test_format_trade_expression_includes_bearish_long_put_context():
    text = _format_trade_expression({
        "trade_mode": "options",
        "options_mode": "aggressive",
        "thesis_direction": "short",
        "position_side": "long",
        "option_type": "put",
        "setup": "stage4",
        "rationale": "bearish long premium put swing",
    })

    assert "Trade Mode: options" in text
    assert "Underlying Thesis: short" in text
    assert "Position Side: long" in text
    assert "Option Type: put" in text
    assert "Strategy Intent: bearish long premium put swing" in text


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
            content=[SimpleNamespace(text='{"conviction": 62, "recommendation": "buy", "reasoning": "ok", "key_risk": "theta"}')],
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
    assert "Underlying Thesis: short" in prompt
    assert "Position Side: long" in prompt
    assert "Option Type: put" in prompt
    assert "Strategy Intent: bearish long premium put swing" in prompt
