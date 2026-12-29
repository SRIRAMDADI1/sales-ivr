"""Usage recording and logging. Depends on models only, never on the web layer."""

from __future__ import annotations

import logging

from sales_ivr.models.session import LLMUsage

logger = logging.getLogger(__name__)


def record_llm_call(usage: LLMUsage) -> None:
    """Send one call to each sink. A failing sink is logged and never blocks the other."""

    from sales_ivr.telemetry.ledger import estimate_cost_usd, record_usage
    from sales_ivr.telemetry.metrics import observe_llm

    try:
        record_usage(usage)
    except Exception:
        logger.exception("usage ledger write failed")
    try:
        cost = estimate_cost_usd(usage.model, usage.prompt_tokens, usage.completion_tokens)
        observe_llm(usage, cost or 0.0)
    except Exception:
        logger.exception("metrics update failed")
