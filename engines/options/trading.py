from __future__ import annotations

from execution.models import ExecutionIntent
from execution.order_manager import OrderResult
from execution.service import ExecutionService

from .models import EntryPlan


class TradingEngine:
    def __init__(self, execution: ExecutionService) -> None:
        self._execution = execution

    async def execute_entry(self, plan: EntryPlan) -> OrderResult:
        intent = ExecutionIntent(
            signal=plan.signal,
            asset_class="option",
            quantity=plan.quantity,
            current_price=plan.option_quote.mid,
            option_quote=plan.option_quote,
            allocation_reason=plan.reason,
        )
        return await self._execution.execute(intent)
