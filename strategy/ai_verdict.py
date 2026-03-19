"""
AI-powered final gate for trade signals.

Uses Claude API to score conviction (0-100) on signals that have already
passed the mechanical 9-check signal gate. Replaces ML models with LLM
judgment for nuanced, context-aware trade evaluation.

Usage:
    from strategy.ai_verdict import ai_verdict

    result = await ai_verdict.evaluate(
        ticker="AAPL", price=185.50, technicals={...}, ...
    )
    if result.conviction >= settings.ai_verdict.min_conviction:
        # proceed with trade
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any

import anthropic

from config.settings import settings
from core.ai_budget import check_daily_budget, compute_cost, log_api_usage

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------

@dataclass
class AIVerdictResult:
    """Structured result from the AI verdict evaluation."""
    conviction: int = 0              # 0-100
    recommendation: str = "neutral"  # strong_buy | buy | neutral | avoid
    reasoning: str = ""              # 2-3 sentence explanation
    key_risk: str = ""               # single biggest risk
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float = 0.0


# ---------------------------------------------------------------------------
# Prompt templates
# ---------------------------------------------------------------------------

_SYSTEM_PROMPT = (
    "You are a senior options trader with 20 years of experience. "
    "Analyze this pre-trade signal and decide if it's worth executing. "
    "Consider the actual trade expression, technicals, fundamentals, sentiment, "
    "market regime, and risk. For options trades, judge the specific expression "
    "(for example buy call vs buy put) rather than generic stock attractiveness. "
    "Return ONLY valid JSON with no markdown formatting, no code fences, "
    "and no extra text."
)

_USER_PROMPT_TEMPLATE = """\
TICKER: {ticker}
CURRENT PRICE: ${price:.2f}

=== TRADE EXPRESSION ===
{trade_expression_text}

=== TECHNICAL ANALYSIS ===
{technicals_text}

=== FUNDAMENTALS ===
{fundamentals_text}

=== NEWS & SENTIMENT ===
Sentiment Score: {sentiment_score:+.2f} (scale: -1 bearish to +1 bullish)
Recent Headlines:
{headlines_text}

=== ANALYST CONSENSUS ===
{analyst_text}

=== UPCOMING EARNINGS ===
{earnings_text}

=== MARKET REGIME ===
Current Regime: {regime}

=== SIGNAL GATE CHECKS PASSED ===
{gate_checks_text}

Based on ALL the above data, evaluate this trade signal.
Return JSON exactly like this (no other text):
{{"conviction": <0-100>, "recommendation": "<strong_buy|buy|neutral|avoid>", "reasoning": "<2-3 sentences>", "key_risk": "<single biggest risk>"}}
"""


# ---------------------------------------------------------------------------
# Formatting helpers
# ---------------------------------------------------------------------------

def _format_dict(d: dict, indent: int = 0) -> str:
    """Format a dict into readable key: value lines."""
    if not d:
        return "  No data available"
    prefix = "  " * indent
    lines = []
    for k, v in d.items():
        if isinstance(v, float):
            lines.append(f"{prefix}{k}: {v:.4f}")
        else:
            lines.append(f"{prefix}{k}: {v}")
    return "\n".join(lines)


def _format_headlines(headlines: list[str], max_count: int = 10) -> str:
    """Format news headlines as a numbered list, capped to avoid token bloat."""
    if not headlines:
        return "  No recent headlines"
    trimmed = headlines[:max_count]
    return "\n".join(f"  {i+1}. {h}" for i, h in enumerate(trimmed))


def _format_analyst(consensus: dict) -> str:
    """Format analyst consensus data."""
    if not consensus:
        return "  No analyst data available"
    parts = []
    if "buy" in consensus:
        parts.append(f"  Buy: {consensus['buy']}")
    if "hold" in consensus:
        parts.append(f"  Hold: {consensus['hold']}")
    if "sell" in consensus:
        parts.append(f"  Sell: {consensus['sell']}")
    if "target_mean" in consensus:
        parts.append(f"  Mean Price Target: ${consensus['target_mean']:.2f}")
    return "\n".join(parts) if parts else _format_dict(consensus)


def _format_earnings(earnings: list) -> str:
    """Format upcoming earnings calendar entries."""
    if not earnings:
        return "  No upcoming earnings"
    lines = []
    for entry in earnings[:3]:
        if isinstance(entry, dict):
            date = entry.get("date", "unknown")
            est = entry.get("epsEstimate", "N/A")
            lines.append(f"  {date} — EPS estimate: {est}")
        else:
            lines.append(f"  {entry}")
    return "\n".join(lines)


def _format_trade_expression(trade_context: dict[str, Any] | None) -> str:
    """Format the intended trade expression for the AI prompt."""
    if not trade_context:
        return "  No explicit trade expression provided"

    lines = []
    trade_mode = trade_context.get("trade_mode")
    if trade_mode:
        lines.append(f"  Trade Mode: {trade_mode}")

    options_mode = trade_context.get("options_mode")
    if options_mode:
        lines.append(f"  Options Mode: {options_mode}")

    thesis = trade_context.get("thesis_direction")
    if thesis:
        lines.append(f"  Underlying Thesis: {thesis}")

    position_side = trade_context.get("position_side")
    if position_side:
        lines.append(f"  Position Side: {position_side}")

    option_type = trade_context.get("option_type")
    if option_type:
        lines.append(f"  Option Type: {option_type}")

    setup = trade_context.get("setup")
    if setup:
        lines.append(f"  Setup: {setup}")

    rationale = trade_context.get("rationale")
    if rationale:
        lines.append(f"  Strategy Intent: {rationale}")

    return "\n".join(lines) if lines else "  No explicit trade expression provided"


# ---------------------------------------------------------------------------
# JSON parsing with fallback
# ---------------------------------------------------------------------------

def _parse_verdict_json(text: str) -> dict[str, Any]:
    """Parse the verdict JSON from Claude's response, with fallback extraction.

    Tries strict JSON parse first. If that fails, attempts to find a JSON
    object in the text and extract conviction from partial content.
    """
    # Strip markdown code fences if present
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
        cleaned = cleaned.strip()

    # Attempt 1: direct JSON parse
    try:
        return json.loads(cleaned)
    except json.JSONDecodeError:
        pass

    # Attempt 2: find JSON object in text
    match = re.search(r"\{[^{}]*\}", text, re.DOTALL)
    if match:
        try:
            return json.loads(match.group())
        except json.JSONDecodeError:
            pass

    # Attempt 3: extract conviction number from text
    conviction_match = re.search(r"conviction[\"':\s]+(\d{1,3})", text, re.IGNORECASE)
    if conviction_match:
        conv = int(conviction_match.group(1))
        logger.warning("Fell back to regex conviction extraction: %d", conv)
        return {
            "conviction": min(conv, 100),
            "recommendation": "neutral",
            "reasoning": "JSON parse failed; conviction extracted from text.",
            "key_risk": "Unparseable AI response — treat with caution.",
        }

    # Complete failure
    raise ValueError(f"Could not parse verdict from response: {text[:200]}")


# ---------------------------------------------------------------------------
# AIVerdict singleton
# ---------------------------------------------------------------------------

class AIVerdict:
    """AI-powered conviction scorer for pre-screened trade signals.

    Singleton — import the module-level `ai_verdict` instance rather than
    instantiating this class directly.
    """

    def __init__(self) -> None:
        self._client: anthropic.Anthropic | None = None

    @property
    def client(self) -> anthropic.Anthropic:
        """Lazily initialise the Anthropic client."""
        if self._client is None:
            self._client = anthropic.Anthropic(api_key=settings.anthropic.api_key)
        return self._client

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def evaluate(
        self,
        ticker: str,
        price: float,
        technicals: dict,
        fundamentals: dict,
        news_headlines: list[str],
        sentiment_score: float,
        analyst_consensus: dict,
        earnings_calendar: list,
        regime: str,
        signal_gate_checks: list[str],
        trade_context: dict[str, Any] | None = None,
    ) -> AIVerdictResult:
        """Score a trade signal that has already passed the mechanical gate.

        Returns an AIVerdictResult. On any error (budget exceeded, API
        failure, parse failure) the result has conviction=0 so the trade
        is safely skipped.
        """
        # ---- Budget guard ------------------------------------------------
        try:
            ok, spent, limit = await check_daily_budget()
            if not ok:
                logger.warning(
                    "AI verdict budget exceeded ($%.2f / $%.2f) — skipping %s",
                    spent, limit, ticker,
                )
                return AIVerdictResult(
                    conviction=0,
                    recommendation="avoid",
                    reasoning=f"Daily AI budget exceeded (${spent:.2f}/${limit:.2f}).",
                    key_risk="budget_exceeded",
                )
        except Exception as exc:
            logger.error("Budget check failed: %s — proceeding cautiously", exc)

        # ---- Build prompt ------------------------------------------------
        user_prompt = _USER_PROMPT_TEMPLATE.format(
            ticker=ticker,
            price=price,
            trade_expression_text=_format_trade_expression(trade_context),
            technicals_text=_format_dict(technicals),
            fundamentals_text=_format_dict(fundamentals),
            sentiment_score=sentiment_score,
            headlines_text=_format_headlines(news_headlines),
            analyst_text=_format_analyst(analyst_consensus),
            earnings_text=_format_earnings(earnings_calendar),
            regime=regime,
            gate_checks_text="\n".join(f"  ✓ {c}" for c in signal_gate_checks)
                             if signal_gate_checks else "  (none recorded)",
        )

        # ---- Call Claude (sync client in a thread) -----------------------
        model = settings.anthropic.model
        max_tokens = settings.anthropic.max_tokens
        timeout_sec = settings.ai_verdict.max_latency_ms / 1000.0

        try:
            response = await asyncio.wait_for(
                asyncio.to_thread(self._call_claude, model, max_tokens, user_prompt),
                timeout=timeout_sec,
            )
        except asyncio.TimeoutError:
            logger.warning(
                "Claude API call timed out after %.1fs for %s (policy=%s)",
                timeout_sec, ticker, settings.ai_verdict.ai_unavailable_policy,
            )
            return AIVerdictResult(
                conviction=0,
                recommendation="avoid",
                reasoning=f"AI call timed out after {timeout_sec:.1f}s.",
                key_risk="ai_timeout",
            )
        except Exception as exc:
            logger.exception("Claude API call failed for %s", ticker)
            return AIVerdictResult(
                conviction=0,
                recommendation="avoid",
                reasoning=f"API call failed: {exc}",
                key_risk="api_error",
            )

        # ---- Parse response & build result -------------------------------
        input_tokens = response.usage.input_tokens
        output_tokens = response.usage.output_tokens
        cost = compute_cost(model, input_tokens, output_tokens)
        raw_text = response.content[0].text

        try:
            parsed = _parse_verdict_json(raw_text)
        except ValueError as exc:
            logger.error("JSON parse failed for %s: %s", ticker, exc)
            return AIVerdictResult(
                conviction=0,
                recommendation="avoid",
                reasoning=f"Response parse error: {exc}",
                key_risk="parse_error",
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost,
            )

        conviction = max(0, min(100, int(parsed.get("conviction", 0))))
        recommendation = parsed.get("recommendation", "neutral")
        if recommendation not in ("strong_buy", "buy", "neutral", "avoid"):
            recommendation = "neutral"

        result = AIVerdictResult(
            conviction=conviction,
            recommendation=recommendation,
            reasoning=str(parsed.get("reasoning", "")),
            key_risk=str(parsed.get("key_risk", "")),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
        )

        # ---- Log usage to DB ---------------------------------------------
        try:
            await log_api_usage(
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                command="ai_verdict",
                ticker=ticker,
            )
        except Exception as exc:
            logger.warning("Failed to log AI verdict usage: %s", exc)

        logger.info(
            "AI verdict for %s: conviction=%d rec=%s cost=$%.4f",
            ticker, result.conviction, result.recommendation, result.cost_usd,
        )
        return result

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _call_claude(
        self,
        model: str,
        max_tokens: int,
        user_prompt: str,
    ) -> anthropic.types.Message:
        """Synchronous Claude API call — runs inside asyncio.to_thread()."""
        return self.client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": user_prompt}],
        )


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

ai_verdict = AIVerdict()
