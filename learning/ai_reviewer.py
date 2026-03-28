from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import anthropic

from config.settings import settings
from core.ai_budget import compute_cost

logger = logging.getLogger(__name__)

_SYSTEM_PROMPT = (
    "You are a trading-strategy review assistant. "
    "You are reviewing deterministic learning statistics about rejected trades. "
    "You must NOT suggest automatic changes or direct config edits. "
    "You may only recommend: TEST, KEEP, or INVESTIGATE. "
    "Human review is always required before any strategy adjustment. "
    "Prefer KEEP when evidence is weak or sample size is small. "
    "Prefer narrow condition-based experiments over broad rule changes. "
    "Return only JSON."
)

_USER_PROMPT_TEMPLATE = """\
Review this daily rejected-trade learning summary.

Deterministic analysis:
{analysis_json}

Deterministic recommendations:
{recommendations_json}

Instructions:
- Suggest at most 3 recommendations.
- Each recommendation must include:
  rule_being_tested, exact_condition, why, sample_size, confidence_level, action_type, human_review_required
- Allowed action_type: TEST, KEEP, INVESTIGATE
- Allowed confidence_level: low, medium, high
- Human review must always be true.
- Do not propose broad global rule changes unless evidence is very strong.
- Focus on narrow, controlled improvements.

Return JSON exactly in this shape:
{{
  "summary": "<short plain-English summary>",
  "recommendations": [
    {{
      "rule_being_tested": "<rule>",
      "exact_condition": "<narrow condition-based experiment or keep condition>",
      "why": "<1-2 sentences>",
      "sample_size": <integer>,
      "confidence_level": "<low|medium|high>",
      "action_type": "<TEST|KEEP|INVESTIGATE>",
      "human_review_required": true
    }}
  ],
  "human_review_required": true
}}
"""


def _parse_review_json(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.strip("`").strip()
        if cleaned.lower().startswith("json"):
            cleaned = cleaned[4:].strip()
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("AI review did not return a JSON object")
    return parsed


def build_review_prompt(
    *,
    analysis: dict[str, Any],
    recommendations: list[dict[str, Any]],
) -> str:
    compact_analysis = {
        "forward_return_column": analysis.get("forward_return_column"),
        "total_rejected_trades": analysis.get("total_rejected_trades"),
        "by_rejection_reason": analysis.get("by_rejection_reason", [])[:10],
    }
    return _USER_PROMPT_TEMPLATE.format(
        analysis_json=json.dumps(compact_analysis, indent=2),
        recommendations_json=json.dumps(recommendations[:3], indent=2),
    )


class LearningAIReviewer:
    def __init__(self) -> None:
        self._client: anthropic.Anthropic | None = None

    @property
    def client(self) -> anthropic.Anthropic:
        if self._client is None:
            self._client = anthropic.Anthropic(api_key=settings.anthropic.api_key)
        return self._client

    def _call_model(self, *, prompt: str) -> tuple[dict[str, Any], dict[str, Any]]:
        model = settings.anthropic.deep_model or settings.anthropic.model
        max_tokens = settings.anthropic.deep_max_tokens or settings.anthropic.max_tokens
        response = self.client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=_SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        )
        text = ""
        for block in getattr(response, "content", []) or []:
            if getattr(block, "type", "") == "text":
                text += getattr(block, "text", "")
        usage = getattr(response, "usage", None)
        input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
        output_tokens = int(getattr(usage, "output_tokens", 0) or 0)
        parsed = _parse_review_json(text)
        meta = {
            "model": model,
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
            "cost_usd": compute_cost(model, input_tokens, output_tokens),
        }
        return parsed, meta

    async def review(
        self,
        *,
        analysis: dict[str, Any],
        recommendations: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        if not settings.anthropic.enabled:
            logger.info("Anthropic disabled; skipping AI learning review")
            return None
        if not settings.anthropic.api_key:
            logger.warning("Anthropic API key missing; skipping AI learning review")
            return None

        prompt = build_review_prompt(analysis=analysis, recommendations=recommendations)
        try:
            parsed, meta = await asyncio.to_thread(self._call_model, prompt=prompt)
        except Exception as exc:
            logger.warning("AI learning review failed: %s", exc)
            return None

        parsed["human_review_required"] = True
        for item in parsed.get("recommendations", [])[:3]:
            item["human_review_required"] = True
        parsed["meta"] = meta
        return parsed


ai_learning_reviewer = LearningAIReviewer()
