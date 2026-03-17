"""
Shared AI cost tracking for Claude API usage.

Used by both telegram_bot.py and strategy/ai_verdict.py.
Tracks daily spend against settings.anthropic.daily_cost_limit_usd.
"""

import logging
from db.connection import db
from config.settings import settings

logger = logging.getLogger(__name__)

# ---- Pricing per million tokens (USD) ----
MODEL_PRICING = {
    "claude-haiku-4-5-20251001": {"input": 0.80, "output": 4.00},
    "claude-sonnet-4-20250514": {"input": 3.00, "output": 15.00},
    "claude-opus-4-20250514": {"input": 15.00, "output": 75.00},
}


def compute_cost(model: str, input_tokens: int, output_tokens: int) -> float:
    """Compute USD cost for a single API call."""
    pricing = MODEL_PRICING.get(model, {"input": 3.0, "output": 15.0})
    return (input_tokens * pricing["input"] + output_tokens * pricing["output"]) / 1_000_000


async def get_daily_cost() -> float:
    """Get total USD spent today."""
    row = await db.fetchval(
        "SELECT COALESCE(SUM(cost_usd), 0) FROM token_usage_log WHERE date = CURRENT_DATE"
    )
    return float(row)


async def check_daily_budget() -> tuple[bool, float, float]:
    """Check if daily budget allows another call. Returns (ok, spent, limit)."""
    limit = settings.anthropic.daily_cost_limit_usd
    spent = await get_daily_cost()
    return spent < limit, spent, limit


async def log_api_usage(
    model: str,
    input_tokens: int,
    output_tokens: int,
    command: str,
    ticker: str = "",
):
    """Log token usage and cost to DB."""
    cost = compute_cost(model, input_tokens, output_tokens)
    try:
        await db.execute(
            """INSERT INTO token_usage_log (date, model, input_tokens, output_tokens, cost_usd, command, ticker)
               VALUES (CURRENT_DATE, $1, $2, $3, $4, $5, $6)""",
            model, input_tokens, output_tokens, cost, command, ticker,
        )
    except Exception as e:
        logger.warning(f"Failed to log token usage: {e}")
