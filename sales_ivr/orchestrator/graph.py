from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Callable
from typing import Any, Literal

from langgraph.graph import END, StateGraph

from sales_ivr.agents.call_intake import call_intake
from sales_ivr.agents.caller_id import caller_id
from sales_ivr.agents.compliance import compliance
from sales_ivr.agents.handoff import handoff
from sales_ivr.agents.intent_router import intent_router
from sales_ivr.agents.objection_handling import objection_handling
from sales_ivr.agents.product_recommendation import product_recommendation
from sales_ivr.agents.quote_generation import quote_generation
from sales_ivr.models import IVRState
from sales_ivr.models.enums import SessionStatus
from sales_ivr.runtime import get_config
from sales_ivr.telemetry.logs import log_context

logger = logging.getLogger(__name__)


def _route_after_intent(
    state: IVRState,
) -> Literal["product_recommendation", "handoff"]:
    if state.route_to_handoff or state.verification_failed:
        return "handoff"
    return "product_recommendation"


def _route_after_product(
    state: IVRState,
) -> Literal["quote_generation", "handoff"]:
    if state.route_to_handoff:
        return "handoff"
    return "quote_generation"


def _route_after_quote(
    state: IVRState,
) -> Literal["compliance", "handoff"]:
    if state.route_to_handoff:
        return "handoff"
    return "compliance"


def _route_after_compliance(
    state: IVRState,
) -> Literal["objection_handling", "handoff", "__end__"]:
    if state.route_to_handoff:
        return "handoff"
    if state.session.quote_only:
        # The caller has not heard the price yet, so there is nothing to react to.
        return "__end__"
    return "objection_handling"


def _route_after_objection(
    state: IVRState,
) -> Literal["quote_generation", "handoff", "__end__"]:
    if state.recalculate_quote:
        return "quote_generation"
    if state.route_to_handoff or state.session.status == SessionStatus.HANDOFF:
        return "handoff"
    return "__end__"


def _logged(name: str, node: Callable[[IVRState], IVRState]) -> Any:
    """Log each step's outcome and duration under the current run ID."""

    def run(state: IVRState) -> IVRState:
        started = time.monotonic()
        result = node(state)
        fields = {
            "node": name,
            "outcome": result.audit_trail[-1].status if result.audit_trail else "unknown",
            "duration_ms": int((time.monotonic() - started) * 1000),
        }
        logger.info("pipeline step", extra={"fields": fields})
        return result

    return run


def build_graph() -> StateGraph:
    """Wire the pipeline. Code verifies, prices and approves; models classify and choose."""

    graph = StateGraph(IVRState)

    graph.add_node("call_intake", _logged("call_intake", call_intake))
    graph.add_node("caller_id", _logged("caller_id", caller_id))
    graph.add_node("intent_router", _logged("intent_router", intent_router))
    graph.add_node("product_recommendation", _logged("product_recommendation", product_recommendation))
    graph.add_node("quote_generation", _logged("quote_generation", quote_generation))
    graph.add_node("compliance", _logged("compliance", compliance))
    graph.add_node("objection_handling", _logged("objection_handling", objection_handling))
    graph.add_node("handoff", _logged("handoff", handoff))

    graph.set_entry_point("call_intake")
    graph.add_edge("call_intake", "caller_id")
    graph.add_edge("caller_id", "intent_router")
    graph.add_conditional_edges("intent_router", _route_after_intent)
    graph.add_conditional_edges("product_recommendation", _route_after_product)
    graph.add_conditional_edges("quote_generation", _route_after_quote)
    graph.add_conditional_edges("compliance", _route_after_compliance)
    graph.add_conditional_edges("objection_handling", _route_after_objection)
    graph.add_edge("handoff", END)

    return graph


def compile_graph():
    return build_graph().compile()


def run_session(state: IVRState) -> IVRState:
    """Run the agent graph, or return input unchanged when Azure LLM is unavailable.

    Raises LLMError when a call fails part way, so no partial result is mistaken for a quote.
    """

    from sales_ivr.llm.client import azure_llm_enabled

    if not azure_llm_enabled():
        # Zero mock processing: echo the input state as the output.
        return state
    state.deadline = time.monotonic() + get_config().runtime.pipeline_timeout_seconds
    with log_context(run_id=uuid.uuid4().hex[:12]):
        return IVRState.model_validate(compile_graph().invoke(state))
