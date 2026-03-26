"""
AI-powered final gate for trade signals.

Uses Claude API to score conviction (0-100) on signals that have already
passed the mechanical 9-check signal gate. Replaces ML models with LLM
judgment for nuanced, context-aware trade evaluation.

Usage:
    from strategy.ai_verdict import ai_verdict, is_ai_trade_approved

    result = await ai_verdict.evaluate(
        ticker="AAPL", price=185.50, technicals={...}, ...
    )
    if is_ai_trade_approved(result, settings.ai_verdict.min_conviction):
        # proceed with trade
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass
from typing import Any

import anthropic

from config.settings import settings
from core.ai_budget import check_daily_budget, compute_cost, log_api_usage

logger = logging.getLogger(__name__)

APPROVING_RECOMMENDATIONS = {"buy", "strong_buy"}

# Sent at most once per process lifetime so a billing outage doesn't flood Telegram.
_billing_alert_sent: bool = False

# ---------------------------------------------------------------------------
# Result dataclass
# ---------------------------------------------------------------------------


@dataclass
class AIVerdictResult:
    """Structured result from the AI verdict evaluation."""

    conviction: int = 0  # 0-100
    recommendation: str = "neutral"  # strong_buy | buy | neutral | avoid
    reasoning: str = ""  # 2-3 sentence explanation
    key_risk: str = ""  # single biggest risk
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
    "Options semantics are authoritative: BUY CALL expresses a bullish view, "
    "BUY PUT expresses a bearish view, and 'long' refers to owning premium, "
    "not bullishness by itself. A bearish thesis paired with a long put is "
    "coherent, not contradictory. A bullish thesis paired with a long call is "
    "coherent, not contradictory. Analyst consensus and long-term fundamentals "
    "are context, not automatic vetoes, for short-horizon technical options "
    "swings. Recommendation labels refer to the proposed trade expression, not "
    "to bullishness or bearishness of the underlying. For BUY PUT, a 'buy' or "
    "'strong_buy' recommendation means approve buying the put, not bullishness "
    "on the stock. Use 'buy' or 'strong_buy' only when you would execute the "
    "exact described option trade. Use 'neutral' or 'avoid' when you would not "
    "execute the exact described trade. Prioritize near-term technical setup and "
    "option tradeability over long-term fundamental disagreement for short-horizon "
    "options swings. "
    "Return ONLY valid JSON with no markdown formatting, no code fences, "
    "and no extra text."
)

_USER_PROMPT_TEMPLATE = """\
TICKER: {ticker}
CURRENT PRICE: ${price:.2f}

=== TRADE EXPRESSION ===
{trade_expression_text}

=== OPTIONS SEMANTICS ===
{options_semantics_text}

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
Recommendation labels approve or reject the proposed trade expression.
For BUY PUT, 'buy' means buy the put, not bullish on the underlying.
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


def _format_options_semantics(trade_context: dict[str, Any] | None) -> str:
    """Format authoritative option-direction semantics for the prompt."""
    if not trade_context or trade_context.get("trade_mode") != "options":
        return "  Not an options trade"

    position_side = str(trade_context.get("position_side") or "").lower()
    option_type = str(trade_context.get("option_type") or "").lower()
    thesis = str(trade_context.get("thesis_direction") or "").lower()

    lines = [
        "  BUY CALL = bullish long-premium expression.",
        "  BUY PUT = bearish long-premium expression.",
        "  'Long' means owning option premium, not bullishness by itself.",
    ]

    if position_side == "long" and option_type == "call":
        lines.append("  Actual Trade: BUY CALL")
        lines.append("  Directional Meaning: bullish exposure via owned call premium.")
        if thesis == "long":
            lines.append("  Semantic Check: bullish thesis + BUY CALL is coherent.")
    elif position_side == "long" and option_type == "put":
        lines.append("  Actual Trade: BUY PUT")
        lines.append("  Directional Meaning: bearish exposure via owned put premium.")
        if thesis == "short":
            lines.append("  Semantic Check: bearish thesis + BUY PUT is coherent.")

    return "\n".join(lines)


def _needs_semantic_retry(
    trade_context: dict[str, Any] | None,
    result: AIVerdictResult,
) -> bool:
    """Detect the known AI failure mode that misreads options semantics."""
    if not trade_context or trade_context.get("trade_mode") != "options":
        return False

    position_side = str(trade_context.get("position_side") or "").lower()
    option_type = str(trade_context.get("option_type") or "").lower()
    thesis = str(trade_context.get("thesis_direction") or "").lower()
    reasoning = f"{result.reasoning} {result.key_risk}".lower()

    if position_side != "long":
        return False

    if "not contradictory" in reasoning or "is coherent" in reasoning:
        return False

    if option_type == "put" and thesis == "short":
        references_put = (
            "long put" in reasoning
            or "long premium put" in reasoning
            or "buy put" in reasoning
            or "put position" in reasoning
        )
        explicit_misread = (
            "actually bullish" in reasoning
            or (
                "bullish" in reasoning
                and ("contradiction" in reasoning or "contradictory" in reasoning)
            )
            or "bearish thesis paired with a long put" in reasoning
            or "bearish thesis with a long put" in reasoning
        )
        return references_put and explicit_misread
    if option_type == "call" and thesis == "long":
        references_call = (
            "long call" in reasoning
            or "long premium call" in reasoning
            or "buy call" in reasoning
            or "call position" in reasoning
        )
        explicit_misread = (
            "actually bearish" in reasoning
            or (
                "bearish" in reasoning
                and ("contradiction" in reasoning or "contradictory" in reasoning)
            )
            or "bullish thesis paired with a long call" in reasoning
            or "bullish thesis with a long call" in reasoning
        )
        return references_call and explicit_misread
    return False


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


def is_approving_recommendation(recommendation: str | None) -> bool:
    """Return True when the model explicitly approves the trade expression."""
    return str(recommendation or "").lower() in APPROVING_RECOMMENDATIONS


def is_ai_trade_approved(result: AIVerdictResult, min_conviction: int) -> bool:
    """Return True when conviction and recommendation both approve the trade."""
    return result.conviction >= min_conviction and is_approving_recommendation(
        result.recommendation
    )


# ---------------------------------------------------------------------------
# Billing failure notifier
# ---------------------------------------------------------------------------


async def _notify_billing_failure(error_detail: str) -> None:
    """Send a one-time Telegram alert when Claude API billing is exhausted."""
    global _billing_alert_sent
    if _billing_alert_sent:
        return
    _billing_alert_sent = True
    try:
        from monitoring.telegram_alerts import telegram_alerter  # avoid circular import

        await telegram_alerter.send_message(
            "⚠️ <b>Claude API billing error — AI verdict disabled</b>\n\n"
            "All trades requiring AI approval are now <b>blocked</b> until the "
            "balance is topped up.\n\n"
            f"Error: <code>{error_detail[:300]}</code>\n\n"
            "Top up at: console.anthropic.com → Billing",
            alert_type="billing_error",
        )
    except Exception:
        logger.exception("Failed to send billing alert via Telegram")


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
                    spent,
                    limit,
                    ticker,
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
            options_semantics_text=_format_options_semantics(trade_context),
            technicals_text=_format_dict(technicals),
            fundamentals_text=_format_dict(fundamentals),
            sentiment_score=sentiment_score,
            headlines_text=_format_headlines(news_headlines),
            analyst_text=_format_analyst(analyst_consensus),
            earnings_text=_format_earnings(earnings_calendar),
            regime=regime,
            gate_checks_text="\n".join(f"  ✓ {c}" for c in signal_gate_checks)
            if signal_gate_checks
            else "  (none recorded)",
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
        except TimeoutError:
            logger.warning(
                "Claude API call timed out after %.1fs for %s (policy=%s)",
                timeout_sec,
                ticker,
                settings.ai_verdict.ai_unavailable_policy,
            )
            return AIVerdictResult(
                conviction=0,
                recommendation="avoid",
                reasoning=f"AI call timed out after {timeout_sec:.1f}s.",
                key_risk="ai_timeout",
            )
        except anthropic.PermissionDeniedError as exc:
            # 403 from Anthropic = billing issue (credit balance exhausted or key revoked).
            logger.error("Claude API billing error for %s: %s", ticker, exc)
            await _notify_billing_failure(str(exc))
            return AIVerdictResult(
                conviction=0,
                recommendation="avoid",
                reasoning=f"Claude API billing error — trades blocked: {exc}",
                key_risk="api_billing",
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

        if _needs_semantic_retry(trade_context, result):
            logger.warning(
                "Retrying AI verdict for %s after options-semantics misread",
                ticker,
            )
            retry_prompt = (
                user_prompt
                + "\n\nIMPORTANT CORRECTION:\n"
                + _format_options_semantics(trade_context)
                + "\n  Re-evaluate using the authoritative mapping above. "
                "Do not treat BUY PUT as bullish or contradictory to a bearish thesis. "
                "Do not treat BUY CALL as bearish or contradictory to a bullish thesis."
            )
            try:
                retry_response = await asyncio.wait_for(
                    asyncio.to_thread(self._call_claude, model, max_tokens, retry_prompt),
                    timeout=timeout_sec,
                )
                retry_input_tokens = retry_response.usage.input_tokens
                retry_output_tokens = retry_response.usage.output_tokens
                retry_cost = compute_cost(model, retry_input_tokens, retry_output_tokens)
                retry_parsed = _parse_verdict_json(retry_response.content[0].text)
                retry_conviction = max(0, min(100, int(retry_parsed.get("conviction", 0))))
                retry_recommendation = retry_parsed.get("recommendation", "neutral")
                if retry_recommendation not in ("strong_buy", "buy", "neutral", "avoid"):
                    retry_recommendation = "neutral"
                result = AIVerdictResult(
                    conviction=retry_conviction,
                    recommendation=retry_recommendation,
                    reasoning=str(retry_parsed.get("reasoning", "")),
                    key_risk=str(retry_parsed.get("key_risk", "")),
                    input_tokens=input_tokens + retry_input_tokens,
                    output_tokens=output_tokens + retry_output_tokens,
                    cost_usd=cost + retry_cost,
                )
            except Exception as exc:
                logger.warning(
                    "AI semantic retry failed for %s: %s -- keeping original verdict",
                    ticker,
                    exc,
                )

        # ---- Log usage to DB ---------------------------------------------
        try:
            await log_api_usage(
                model=model,
                input_tokens=result.input_tokens,
                output_tokens=result.output_tokens,
                command="ai_verdict",
                ticker=ticker,
            )
        except Exception as exc:
            logger.warning("Failed to log AI verdict usage: %s", exc)

        logger.info(
            "AI verdict for %s: conviction=%d rec=%s cost=$%.4f",
            ticker,
            result.conviction,
            result.recommendation,
            result.cost_usd,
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
